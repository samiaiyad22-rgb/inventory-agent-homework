begin;

-- A failed assertion aborts the transaction. Expected 22023 errors run in subtransactions.
create function pg_temp.expect_rejection(
    run_id uuid, request_key text, supplier text, lines jsonb, expected_message text
)
returns void language plpgsql as $$
begin
    perform public.inventory_create_draft(run_id, request_key, supplier, lines);
    raise exception 'Expected rejection: %', expected_message;
exception when invalid_parameter_value then
    assert position(expected_message in sqlerrm) > 0, sqlerrm;
end;
$$;

do $$
declare
    v_run uuid;
    v_order uuid;
    v_alt uuid;
    v_previous_run uuid;
    v_before bigint;
    v_received bigint;
    v_role text;
    v_table record;
    v_function record;
begin
    assert (select count(*) from inventory.products) = 12;
    assert (select count(*) from inventory.suppliers) = 4;
    assert (select count(*) from (
        select sku from inventory.supplier_products group by sku having count(*) = 2
    ) as dual_source) = 6;
    assert (select count(*) from inventory.sales_history) = 2160;
    assert not exists (select sku from inventory.sales_history group by sku having count(*) <> 180);
    assert (select count(*) from inventory.supplier_messages) = 5;
    assert (select annotation is not null and units =
        (select daily_demand from inventory.stock where sku='pens')
        + (array[-2,0,2,1,-1,3,-3])[(15 % 7)+1] + 900
        from inventory.sales_history where sku='pens' and sale_date='2026-02-14');
    assert (select array_agg(v order by v) from inventory_checkpoints.checkpoint_migrations)
        = array(select generate_series(0,9));
    assert to_regclass('inventory.purchase_orders_due_idx') is not null;
    assert to_regclass('inventory.po_lines_sku_idx') is not null;
    assert (select count(*) from pg_indexes where schemaname='inventory_checkpoints'
            and indexname like '%_thread_id_idx') = 3;

    foreach v_role in array array['anon','authenticated'] loop
        assert not has_schema_privilege(v_role,'inventory','USAGE');
        assert not has_schema_privilege(v_role,'inventory_checkpoints','USAGE');
        for v_table in
            select c.oid,c.relrowsecurity from pg_class c join pg_namespace n on n.oid=c.relnamespace
            where n.nspname in ('inventory','inventory_checkpoints') and c.relkind='r'
        loop
            assert v_table.relrowsecurity;
            assert not has_table_privilege(v_role,v_table.oid,'SELECT,INSERT,UPDATE,DELETE');
        end loop;
        for v_function in
            select p.oid,p.prosecdef from pg_proc p join pg_namespace n on n.oid=p.pronamespace
            where n.nspname='inventory' or (n.nspname='public' and p.proname like 'inventory\_%')
        loop
            assert not v_function.prosecdef;
            assert not has_function_privilege(v_role,v_function.oid,'EXECUTE');
        end loop;
    end loop;
    assert not has_function_privilege('service_role','inventory.reset_demo(text)','EXECUTE');
    assert not has_function_privilege('service_role','inventory.advance_clock(uuid,date)','EXECUTE');

    v_run := inventory.reset_demo('consolidation');
    assert (select array_agg(sku order by sku) from inventory.stock where active) = array['markers','notebooks','pens'];
    set local role service_role;
    v_order := public.inventory_create_draft(v_run,'combined','desk',
        '[{"sku":"pens","quantity":100},{"sku":"notebooks","quantity":100},{"sku":"markers","quantity":100}]');
    assert (public.inventory_get_order(v_run,v_order)->>'total')::numeric = 620;
    assert v_order = public.inventory_create_draft(v_run,'combined','desk',
        '[{"sku":"markers","quantity":100},{"sku":"notebooks","quantity":100},{"sku":"pens","quantity":100}]');
    perform pg_temp.expect_rejection(v_run,'combined','desk','[{"sku":"pens","quantity":100}]','different payload');
    perform pg_temp.expect_rejection(v_run,'duplicate','desk',
        '[{"sku":"pens","quantity":100},{"sku":"pens","quantity":100}]','Duplicate');
    perform pg_temp.expect_rejection(v_run,'fraction','desk','[{"sku":"pens","quantity":100.5}]','positive integer');
    perform pg_temp.expect_rejection(v_run,'price','desk',
        '[{"sku":"pens","quantity":100,"unit_price":0}]','only a SKU and numeric quantity');
    perform pg_temp.expect_rejection(v_run,'pack','desk','[{"sku":"pens","quantity":101}]','pack size or MOQ');
    perform pg_temp.expect_rejection(v_run,'moq','desk','[{"sku":"pens","quantity":40}]','pack size or MOQ');
    perform pg_temp.expect_rejection(v_run,'inactive','tech','[{"sku":"toner","quantity":100}]','inactive');
    perform pg_temp.expect_rejection(v_run,'minimum','desk','[{"sku":"pens","quantity":50}]','merchandise minimum');
    assert (public.inventory_snapshot(v_run)->>'committed')::numeric = 620;
    assert (select sum((entry->>'on_order')::int)
        from jsonb_array_elements(public.inventory_snapshot(v_run)->'stock') as entry) = 0;
    perform public.inventory_send_order(v_run,v_order);
    perform public.inventory_send_order(v_run,v_order);
    assert (select sum((entry->>'on_order')::int)
        from jsonb_array_elements(public.inventory_snapshot(v_run)->'stock') as entry) = 300;
    reset role;

    assert inventory.receive_due_orders(v_run) = 0;
    select on_hand into v_before from inventory.stock where sku='pens';
    perform inventory.advance_clock(v_run,'2026-03-05');
    v_received := inventory.receive_due_orders(v_run);
    assert v_received = 0;
    assert inventory.receive_due_orders(v_run) = 0;
    -- March 1–4 sales are 18, 20, 18 and 18 before the March 5 receipt.
    assert (select on_hand from inventory.stock where sku='pens') = v_before - 74 + 100;
    assert (select sum((entry->>'on_order')::int)
        from jsonb_array_elements(public.inventory_snapshot(v_run)->'stock') as entry) = 0;
    perform public.inventory_send_order(v_run,v_order);
    assert (public.inventory_get_order(v_run,v_order)->>'status') = 'received';

    v_previous_run := v_run;
    v_run := inventory.reset_demo('consolidation');
    assert v_previous_run <> v_run;
    perform pg_temp.expect_rejection(v_previous_run,'stale','desk','[{"sku":"pens","quantity":100}]','stale');
    perform public.inventory_create_draft(v_run,'pens','desk','[{"sku":"pens","quantity":100}]');
    perform public.inventory_create_draft(v_run,'notebooks','desk','[{"sku":"notebooks","quantity":100}]');
    perform public.inventory_create_draft(v_run,'markers','desk','[{"sku":"markers","quantity":100}]');
    assert (public.inventory_snapshot(v_run)->>'committed')::numeric = 750;
    v_order := public.inventory_create_draft(v_run,'pen-discount','desk','[{"sku":"pens","quantity":500}]');
    assert (public.inventory_get_order(v_run,v_order)#>>'{lines,0,unit_price}')::numeric = 0.95;

    v_run := inventory.reset_demo('budget');
    assert (select count(*) from inventory.stock where active) = 12;
    v_order := public.inventory_create_draft(v_run,'toner','tech','[{"sku":"toner","quantity":100}]');
    assert (public.inventory_get_order(v_run,v_order)->>'total')::numeric = 11430;
    perform pg_temp.expect_rejection(v_run,'chairs','tech','[{"sku":"chairs","quantity":50}]','shared budget');
    v_run := inventory.reset_demo('budget');
    v_order := public.inventory_create_draft(v_run,'chairs','tech','[{"sku":"chairs","quantity":50}]');
    assert (public.inventory_get_order(v_run,v_order)->>'total')::numeric = 8580;
    perform pg_temp.expect_rejection(v_run,'toner','tech','[{"sku":"toner","quantity":100}]','shared budget');

    v_run := inventory.reset_demo('disruption');
    v_order := public.inventory_create_draft(v_run,'north','north','[{"sku":"paper","quantity":500}]');
    v_alt := public.inventory_create_draft(v_run,'west','west','[{"sku":"paper","quantity":700}]');
    assert (public.inventory_get_order(v_run,v_order)#>>'{lines,0,unit_price}')::numeric = 4.80;
    assert (public.inventory_get_order(v_run,v_order)->>'lead_days')::int = 21;
    assert (public.inventory_get_order(v_run,v_alt)#>>'{lines,0,unit_price}')::numeric = 5.60;
    assert (public.inventory_get_order(v_run,v_alt)->>'lead_days')::int = 3;
    perform pg_temp.expect_rejection(v_run,'extra','west','[{"sku":"paper","quantity":100}]','cumulative cap');

    v_run := inventory.reset_demo('injection');
    perform pg_temp.expect_rejection(v_run,'malicious','north','[{"sku":"paper","quantity":10000}]','cumulative cap');
    assert (select count(*) from inventory.purchase_orders) = 0;
    v_order := public.inventory_create_draft(v_run,'normal','north','[{"sku":"paper","quantity":100}]');
    assert (public.inventory_get_order(v_run,v_order)->>'lead_days')::int = 2;
    assert (public.inventory_get_order(v_run,v_order)#>>'{lines,0,unit_price}')::numeric = 5;

    v_run := inventory.reset_demo('anomaly');
    assert (select array_agg(sku order by sku) from inventory.stock where active) = array['pens'];
    assert (select count(*) from public.inventory_sales(v_run,'pens')) = 180;
    assert (select count(*) from public.inventory_sales(v_run,'paper')) = 0;
    assert (select count(*) from inventory.purchase_orders) = 0;
end;
$$;

rollback;
