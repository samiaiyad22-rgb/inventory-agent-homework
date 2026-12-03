alter table inventory.purchase_orders
    add column cancelled_on date,
    add column cancellation_reason text,
    drop constraint purchase_orders_status_check,
    drop constraint purchase_orders_check,
    add constraint purchase_orders_lifecycle_check check (
        (
            cancelled_on is null and cancellation_reason is null and (
                (status = 'draft' and sent_on is null and due_on is null and received_on is null)
                or (status = 'sent' and sent_on is not null and due_on is not null and received_on is null)
                or (status = 'received' and sent_on is not null and due_on is not null
                    and received_on is not null and received_on >= due_on)
            )
        )
        or (
            status = 'cancelled' and cancelled_on is not null and cancelled_on >= greatest(created_on, sent_on)
            and cancellation_reason is not null and length(btrim(cancellation_reason)) between 1 and 1000
            and received_on is null and ((sent_on is null) = (due_on is null))
        )
    );

grant update (cancelled_on, cancellation_reason) on inventory.purchase_orders to service_role;

create function public.inventory_cancel_order(p_run_id uuid, p_order_id uuid, p_reason text)
returns jsonb
language plpgsql security invoker set search_path = ''
as $$
declare
    v_state inventory.demo_state := inventory.lock_run(p_run_id);
    v_order inventory.purchase_orders;
begin
    if p_reason is null or p_reason !~ '[^[:space:]]' or length(p_reason) > 1000 then
        raise exception 'Provide a cancellation reason of 1 to 1000 characters' using errcode = '22023';
    end if;

    select * into v_order from inventory.purchase_orders
    where run_id = p_run_id and order_id = p_order_id;
    if not found then
        raise exception 'Unknown order for this run' using errcode = '22023';
    end if;
    if v_order.status = 'received' then
        raise exception 'A received order cannot be cancelled' using errcode = '22023';
    end if;

    -- Retrying a successful cancellation keeps the original audit details.
    if v_order.status <> 'cancelled' then
        update inventory.purchase_orders
        set status = 'cancelled', cancelled_on = v_state.simulated_date,
            cancellation_reason = btrim(p_reason)
        where run_id = p_run_id and order_id = p_order_id
        returning * into v_order;
    end if;

    return jsonb_build_object(
        'order_id', v_order.order_id, 'status', v_order.status,
        'cancelled_on', v_order.cancelled_on, 'cancellation_reason', v_order.cancellation_reason
    );
end;
$$;

revoke all on function public.inventory_cancel_order(uuid,uuid,text)
    from public, anon, authenticated, service_role;
grant execute on function public.inventory_cancel_order(uuid,uuid,text) to service_role;

create or replace function public.inventory_create_draft(
    p_run_id uuid, p_request_key text, p_supplier_id text, p_lines jsonb
)
returns uuid
language plpgsql security invoker set search_path = ''
as $$
declare
    v_state inventory.demo_state := inventory.lock_run(p_run_id);
    v_supplier inventory.suppliers;
    v_existing inventory.purchase_orders;
    v_item jsonb;
    v_lines jsonb;
    v_line record;
    v_quantity numeric;
    v_reserved bigint;
    v_merchandise numeric := 0;
    v_committed numeric;
    v_shipping numeric;
    v_lead integer := 0;
    v_priced jsonb := '[]'::jsonb;
    v_order_id uuid;
begin
    if p_request_key is null or length(btrim(p_request_key)) not between 1 and 128
       or length(p_request_key) > 128 then
        raise exception 'Invalid idempotency key' using errcode = '22023';
    end if;
    if jsonb_typeof(p_lines) is distinct from 'array' then
        raise exception 'Lines must be a JSON array' using errcode = '22023';
    end if;
    if jsonb_array_length(p_lines) not between 1 and 12 then
        raise exception 'An order requires between 1 and 12 lines' using errcode = '22023';
    end if;

    for v_item in select value from jsonb_array_elements(p_lines) loop
        if jsonb_typeof(v_item) is distinct from 'object'
           or jsonb_typeof(v_item->'sku') is distinct from 'string'
           or jsonb_typeof(v_item->'quantity') is distinct from 'number'
           or (v_item - 'sku' - 'quantity') <> '{}'::jsonb then
            raise exception 'Each line requires only a SKU and numeric quantity' using errcode = '22023';
        end if;
        v_quantity := (v_item->>'quantity')::numeric;
        if v_quantity <> trunc(v_quantity) or v_quantity not between 1 and 2147483647 then
            raise exception 'Quantity must be a positive integer' using errcode = '22023';
        end if;
    end loop;

    if (select count(distinct value->>'sku') from jsonb_array_elements(p_lines))
       <> jsonb_array_length(p_lines) then
        raise exception 'Duplicate SKU lines' using errcode = '22023';
    end if;
    select jsonb_agg(jsonb_build_object(
        'sku', value->>'sku', 'quantity', (value->>'quantity')::numeric::integer
    ) order by value->>'sku') into v_lines from jsonb_array_elements(p_lines);

    select * into v_existing from inventory.purchase_orders
    where run_id = p_run_id and request_key = p_request_key;
    if found then
        if v_existing.supplier_id is distinct from p_supplier_id
           or v_existing.request_lines is distinct from v_lines then
            raise exception 'Idempotency key already used with a different payload' using errcode = '22023';
        end if;
        if v_existing.status = 'cancelled' then
            raise exception 'The idempotency key belongs to a cancelled order' using errcode = '22023';
        end if;
        return v_existing.order_id;
    end if;

    select * into v_supplier from inventory.suppliers where supplier_id = p_supplier_id;
    if not found then
        raise exception 'Unknown supplier' using errcode = '22023';
    end if;

    for v_line in
        select input.sku, input.quantity, catalog.pack, catalog.moq,
               catalog.lead_days, stock.active, stock.cumulative_cap,
               coalesce(discount.unit_price, catalog.unit_price) as unit_price
        from jsonb_to_recordset(v_lines) as input(sku text, quantity integer)
        left join inventory.supplier_products as catalog
            on catalog.supplier_id = p_supplier_id and catalog.sku = input.sku
        left join inventory.stock as stock on stock.sku = input.sku
        left join lateral (
            select breaks.unit_price from inventory.price_breaks as breaks
            where breaks.supplier_id = p_supplier_id and breaks.sku = input.sku
                  and breaks.minimum_quantity <= input.quantity
            order by breaks.minimum_quantity desc limit 1
        ) as discount on true
    loop
        if v_line.pack is null or v_line.active is not true then
            raise exception 'SKU % is inactive or unavailable from this supplier', v_line.sku using errcode = '22023';
        end if;
        if v_line.quantity < v_line.moq or v_line.quantity % v_line.pack <> 0 then
            raise exception 'SKU % violates pack size or MOQ', v_line.sku using errcode = '22023';
        end if;
        select coalesce(sum(line.quantity),0) into v_reserved
        from inventory.po_lines as line join inventory.purchase_orders as po using (order_id)
        where po.run_id = p_run_id and po.status <> 'cancelled' and line.sku = v_line.sku;
        if v_reserved + v_line.quantity > v_line.cumulative_cap then
            raise exception 'SKU % exceeds its cumulative cap', v_line.sku using errcode = '22023';
        end if;
        v_merchandise := v_merchandise + v_line.quantity * v_line.unit_price;
        v_lead := greatest(v_lead, case
            when v_state.scenario = 'disruption' and p_supplier_id = 'north' and v_line.sku = 'paper'
            then 21 else v_line.lead_days end);
        v_priced := v_priced || jsonb_build_array(jsonb_build_object(
            'sku', v_line.sku, 'quantity', v_line.quantity, 'unit_price', v_line.unit_price
        ));
    end loop;

    if v_merchandise < v_supplier.minimum_merchandise then
        raise exception 'Supplier merchandise minimum is unmet' using errcode = '22023';
    end if;
    v_shipping := case when v_merchandise < v_supplier.free_shipping_at then v_supplier.shipping_fee else 0 end;
    select coalesce(sum(total), 0) into v_committed from inventory.purchase_orders where run_id = p_run_id and status <> 'cancelled';
    if v_committed + v_merchandise + v_supplier.ordering_fee + v_shipping > v_state.budget then
        raise exception 'Order exceeds remaining shared budget' using errcode = '22023';
    end if;

    insert into inventory.purchase_orders
        (run_id,supplier_id,request_key,request_lines,created_on,lead_days,merchandise,ordering_fee,shipping_fee)
    values
        (p_run_id,p_supplier_id,p_request_key,v_lines,v_state.simulated_date,v_lead,
         v_merchandise,v_supplier.ordering_fee,v_shipping)
    returning order_id into v_order_id;
    insert into inventory.po_lines (order_id,sku,quantity,unit_price)
    select v_order_id, sku,quantity,unit_price
    from jsonb_to_recordset(v_priced) as line(sku text, quantity integer, unit_price numeric);
    return v_order_id;
end;
$$;

create or replace function public.inventory_send_order(p_run_id uuid, p_order_id uuid)
returns uuid
language plpgsql security invoker set search_path = ''
as $$
declare
    v_state inventory.demo_state := inventory.lock_run(p_run_id);
    v_status text;
begin
    select status into v_status from inventory.purchase_orders
    where run_id = p_run_id and order_id = p_order_id;
    if not found then
        raise exception 'Unknown order for this run' using errcode = '22023';
    end if;
    if v_status = 'cancelled' then
        raise exception 'A cancelled order cannot be sent' using errcode = '22023';
    end if;
    update inventory.purchase_orders
    set status = 'sent', sent_on = v_state.simulated_date, due_on = v_state.simulated_date + lead_days
    where run_id = p_run_id and order_id = p_order_id and status = 'draft';
    return p_order_id;
end;
$$;

create or replace function public.inventory_snapshot(p_run_id uuid)
returns jsonb
language sql stable security invoker set search_path = ''
as $$
    select jsonb_build_object(
        'state', to_jsonb(state) - 'singleton', 'committed', coalesce((
            select sum(total) from inventory.purchase_orders where run_id = state.run_id and status <> 'cancelled'
        ),0),
        'stock', (
            select jsonb_agg(to_jsonb(stock) || jsonb_build_object(
                'on_order', coalesce((
                    select sum(line.quantity) from inventory.po_lines as line
                    join inventory.purchase_orders as po using (order_id)
                    where po.run_id = state.run_id and po.status = 'sent' and line.sku = stock.sku
                ),0)
            ) order by stock.sku)
            from inventory.stock as stock where stock.active
        ),
        'offers', (
            select jsonb_agg(to_jsonb(offer) || jsonb_build_object(
                'supplier', to_jsonb(supplier),
                'effective_lead_days', case
                    when state.scenario = 'disruption' and offer.supplier_id = 'north' and offer.sku = 'paper'
                    then 21 else offer.lead_days end,
                'price_breaks', coalesce((
                    select jsonb_agg(to_jsonb(price) order by price.minimum_quantity)
                    from inventory.price_breaks as price
                    where price.supplier_id = offer.supplier_id and price.sku = offer.sku
                ),'[]'::jsonb)
            ) order by offer.sku, offer.supplier_id)
            from inventory.supplier_products as offer
            join inventory.stock as stock using (sku)
            join inventory.suppliers as supplier using (supplier_id)
            where stock.active
        ),
        'message', (select to_jsonb(message) from inventory.supplier_messages as message where scenario = state.scenario)
    )
    from inventory.demo_state as state where state.run_id = p_run_id;
$$;

create or replace function public.inventory_planning_state(p_run_id uuid)
returns jsonb
language sql stable security invoker set search_path = ''
as $$
    select (snapshot - 'message') || jsonb_build_object(
        'supplier_message', snapshot->'message',
        'reserved_by_sku', coalesce((
            select jsonb_object_agg(sku, units) from (
                select line.sku, sum(line.quantity) as units
                from inventory.po_lines as line join inventory.purchase_orders as po using (order_id)
                where po.run_id = p_run_id and po.status <> 'cancelled' group by line.sku
            ) as committed
        ), '{}'::jsonb),
        'scheduled_receipts', coalesce((
            select jsonb_agg(to_jsonb(receipt) order by due_on, sku) from (
                select po.due_on, line.sku, sum(line.quantity) as quantity
                from inventory.po_lines as line join inventory.purchase_orders as po using (order_id)
                where po.run_id = p_run_id and po.status = 'sent' group by po.due_on, line.sku
            ) as receipt
        ), '[]'::jsonb),
        'supplier_notices', coalesce((
            select jsonb_agg((to_jsonb(notice) - 'run_id') ||
                jsonb_build_object('message_id', 'notice:' || to_char(received_on, 'YYYY-MM-DD'))
                order by received_on)
            from inventory.supplier_notices as notice
            where run_id = p_run_id
              and received_on >= (snapshot->'state'->>'simulated_date')::date - 30
        ), '[]'::jsonb)
    )
    from public.inventory_snapshot(p_run_id) as s(snapshot)
    where snapshot is not null;
$$;
