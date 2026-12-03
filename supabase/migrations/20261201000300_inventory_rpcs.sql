create function inventory.lock_run(p_run_id uuid)
returns inventory.demo_state
language plpgsql security invoker set search_path = ''
as $$
declare
    v_state inventory.demo_state;
begin
    -- Create a row version so concurrent repeatable-read transactions must retry
    -- instead of calculating reservations from an older snapshot.
    update inventory.demo_state set singleton = true where singleton
    returning * into v_state;
    if not found or v_state.run_id is distinct from p_run_id then
        raise exception 'Run is missing or stale' using errcode = '22023';
    end if;
    return v_state;
end;
$$;

create function public.inventory_create_draft(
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
        where po.run_id = p_run_id and line.sku = v_line.sku;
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
    select coalesce(sum(total), 0) into v_committed from inventory.purchase_orders where run_id = p_run_id;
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

create function public.inventory_send_order(p_run_id uuid, p_order_id uuid)
returns uuid
language plpgsql security invoker set search_path = ''
as $$
declare
    v_state inventory.demo_state := inventory.lock_run(p_run_id);
begin
    if not exists (select 1 from inventory.purchase_orders where run_id = p_run_id and order_id = p_order_id) then
        raise exception 'Unknown order for this run' using errcode = '22023';
    end if;
    update inventory.purchase_orders
    set status = 'sent', sent_on = v_state.simulated_date, due_on = v_state.simulated_date + lead_days
    where run_id = p_run_id and order_id = p_order_id and status = 'draft';
    return p_order_id;
end;
$$;

create function inventory.advance_clock(p_run_id uuid, p_to date)
returns date
language plpgsql security invoker set search_path = ''
as $$
declare
    v_state inventory.demo_state := inventory.lock_run(p_run_id);
begin
    if p_to is null or not isfinite(p_to) or p_to < v_state.simulated_date then
        raise exception 'Clock must move forward to a finite date' using errcode = '22023';
    end if;
    update inventory.demo_state set simulated_date = p_to where singleton;
    return p_to;
end;
$$;

create function inventory.receive_due_orders(p_run_id uuid)
returns bigint
language plpgsql security invoker set search_path = ''
as $$
declare
    v_state inventory.demo_state := inventory.lock_run(p_run_id);
    v_received bigint;
begin
    with received as (
        update inventory.purchase_orders
        set status = 'received', received_on = v_state.simulated_date
        where run_id = p_run_id and status = 'sent' and due_on <= v_state.simulated_date
        returning order_id
    ), quantities as (
        select line.sku, sum(line.quantity) as units
        from received join inventory.po_lines as line using (order_id)
        group by line.sku
    ), updated_stock as (
        update inventory.stock as stock set on_hand = stock.on_hand + quantities.units
        from quantities where stock.sku = quantities.sku
    )
    select count(*) into v_received from received;
    return v_received;
end;
$$;

create function public.inventory_snapshot(p_run_id uuid)
returns jsonb
language sql stable security invoker set search_path = ''
as $$
    select jsonb_build_object(
        'state', to_jsonb(state) - 'singleton', 'committed', coalesce((
            select sum(total) from inventory.purchase_orders where run_id = state.run_id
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

create function public.inventory_sales(p_run_id uuid, p_sku text)
returns table(sale_date date, units integer, annotation text)
language sql stable security invoker set search_path = ''
as $$
    select sales.sale_date, sales.units, sales.annotation
    from inventory.sales_history as sales join inventory.stock as stock using (sku)
    where sales.sku = p_sku and stock.active
          and exists (select 1 from inventory.demo_state as state where state.run_id = p_run_id)
    order by sales.sale_date;
$$;

create function public.inventory_get_order(p_run_id uuid, p_order_id uuid)
returns jsonb
language sql stable security invoker set search_path = ''
as $$
    select (to_jsonb(po) - 'request_lines') || jsonb_build_object('lines', (
        select jsonb_agg(to_jsonb(line) - 'order_id' order by line.sku)
        from inventory.po_lines as line where line.order_id = po.order_id
    ))
    from inventory.purchase_orders as po where po.run_id = p_run_id and po.order_id = p_order_id;
$$;

create function public.inventory_record_decision(p_run_id uuid, p_decision text)
returns uuid
language plpgsql security invoker set search_path = ''
as $$
declare
    v_state inventory.demo_state := inventory.lock_run(p_run_id);
    v_decision uuid;
begin
    insert into inventory.agent_decisions (run_id,simulated_date,decision)
    values (v_state.run_id,v_state.simulated_date,p_decision) returning decision_id into v_decision;
    return v_decision;
end;
$$;

revoke all on function inventory.lock_run(uuid), inventory.advance_clock(uuid,date),
    inventory.receive_due_orders(uuid) from public, anon, authenticated, service_role;
grant execute on function inventory.lock_run(uuid) to service_role;

revoke all on function public.inventory_create_draft(uuid,text,text,jsonb),
    public.inventory_send_order(uuid,uuid), public.inventory_snapshot(uuid), public.inventory_sales(uuid,text),
    public.inventory_get_order(uuid,uuid), public.inventory_record_decision(uuid,text)
    from public, anon, authenticated, service_role;
grant execute on function public.inventory_create_draft(uuid,text,text,jsonb),
    public.inventory_send_order(uuid,uuid), public.inventory_snapshot(uuid), public.inventory_sales(uuid,text),
    public.inventory_get_order(uuid,uuid), public.inventory_record_decision(uuid,text) to service_role;
