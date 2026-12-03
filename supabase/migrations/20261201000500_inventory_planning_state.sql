create function public.inventory_planning_state(p_run_id uuid)
returns jsonb
language sql stable security invoker set search_path = ''
as $$
    select snapshot || jsonb_build_object(
        'reserved_by_sku', coalesce((
            select jsonb_object_agg(sku, units) from (
                select line.sku, sum(line.quantity) as units
                from inventory.po_lines as line join inventory.purchase_orders as po using (order_id)
                where po.run_id = p_run_id
                group by line.sku
            ) as committed
        ), '{}'::jsonb),
        'scheduled_receipts', coalesce((
            select jsonb_agg(to_jsonb(receipt) order by due_on, sku) from (
                select po.due_on, line.sku, sum(line.quantity) as quantity
                from inventory.po_lines as line join inventory.purchase_orders as po using (order_id)
                where po.run_id = p_run_id and po.status = 'sent'
                group by po.due_on, line.sku
            ) as receipt
        ), '[]'::jsonb)
    )
    from public.inventory_snapshot(p_run_id) as s(snapshot)
    where snapshot is not null;
$$;

revoke all on function public.inventory_planning_state(uuid) from public, anon, authenticated, service_role;
grant execute on function public.inventory_planning_state(uuid) to service_role;
