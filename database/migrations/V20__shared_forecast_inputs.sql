-- 每个资产/目标/期限批次只保存一份完整输入；旧执行项继续使用原内联快照。
create table forecast_input_snapshot (
    id uuid primary key,
    created_at timestamptz not null default now(),
    snapshot jsonb not null
);
create trigger forecast_input_snapshot_immutable before update or delete on forecast_input_snapshot
for each row execute function reject_prediction_mutation();

-- 只增加可空引用，不改写历史大字段，也不在低剩余空间下重建旧表。
alter table forecast_run_item add column shared_snapshot_id uuid references forecast_input_snapshot(id);
