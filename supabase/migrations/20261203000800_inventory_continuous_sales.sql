alter table inventory.sales_history
    add column unmet_units integer not null default 0 check (unmet_units >= 0);

create or replace function inventory.advance_clock(p_run_id uuid, p_to date)
returns date
language plpgsql security invoker set search_path = ''
as $$
declare
    v_state inventory.demo_state := inventory.lock_run(p_run_id);
    v_day date := v_state.simulated_date;
    -- The exercise's forward schedule is indexed by ISO weekday, Monday first.
    v_factors constant numeric[] := array[1.10, 1.00, 1.00, 1.10, 1.20, 0.60, 1.00];
begin
    if p_to is null or not isfinite(p_to) or p_to < v_day then
        raise exception 'Clock must move forward to a finite date' using errcode = '22023';
    end if;
    if p_to = v_day then
        return p_to;
    end if;

    while v_day < p_to loop
        perform inventory.receive_due_orders(p_run_id);

        with demand as (
            select sku, on_hand,
                   round(daily_demand * v_factors[extract(isodow from v_day)::integer])::integer as units
            from inventory.stock
        ), sales as (
            insert into inventory.sales_history (sku, sale_date, units, unmet_units)
            select sku, v_day, least(on_hand, units), greatest(units - on_hand, 0)
            from demand
            returning sku, units
        )
        update inventory.stock as stock
        set on_hand = stock.on_hand - sales.units
        from sales where stock.sku = sales.sku;

        v_day := v_day + 1;
        update inventory.demo_state set simulated_date = v_day where singleton;
    end loop;

    -- Arrive at the start of the destination day. Its sales are still pending.
    perform inventory.receive_due_orders(p_run_id);
    return p_to;
end;
$$;
