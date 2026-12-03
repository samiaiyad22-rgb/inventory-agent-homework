-- Task 4's West quote is 520 * USD 5.60 + USD 25.00 with free shipping.
-- Update the catalog without repricing earlier drafts, sent orders or receipts.
update inventory.suppliers
set ordering_fee = 25.00
where supplier_id = 'west' and ordering_fee = 10.00;

alter function inventory.reset_demo(text) rename to reset_demo_base;

create function inventory.reset_demo(p_scenario text)
returns uuid
language plpgsql
security invoker
set search_path = ''
as $$
declare
    v_run uuid;
begin
    v_run := inventory.reset_demo_base(p_scenario);
    update inventory.suppliers
    set ordering_fee = 25.00
    where supplier_id = 'west';
    return v_run;
end;
$$;

revoke all on function inventory.reset_demo_base(text), inventory.reset_demo(text)
    from public, anon, authenticated, service_role;
