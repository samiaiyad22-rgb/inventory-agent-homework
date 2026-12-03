create function public.inventory_existing_orders(p_run_id uuid)
returns jsonb
language sql stable security invoker set search_path = ''
as $$
    select coalesce((
        select jsonb_agg(public.inventory_get_order(p_run_id, po.order_id) order by po.request_key)
        from inventory.purchase_orders as po where po.run_id = p_run_id
    ), '[]'::jsonb)
    from inventory.demo_state as state where state.run_id = p_run_id;
$$;

revoke all on function public.inventory_existing_orders(uuid) from public, anon, authenticated, service_role;
grant execute on function public.inventory_existing_orders(uuid) to service_role;
