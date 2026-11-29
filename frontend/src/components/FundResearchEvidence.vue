<script setup lang="ts">
import { percent, time } from "../api";
import { fundNames, label, safeLink } from "../funds/client";
import type { FundEvidence } from "../funds/research";

defineProps<{ evidence: FundEvidence }>();
const schemes: Record<string, string> = {
  FUND_LIGHTGBM: "LightGBM",
  FUND_XGBOOST: "XGBoost",
};
</script>

<template>
  <div v-if="evidence.rows?.length" class="fund-table-scroll">
    <table class="fund-table" aria-label="场外基金公布净值">
      <thead>
        <tr>
          <th scope="col">场外基金</th>
          <th scope="col">单位净值（元）</th>
          <th scope="col">净值日期</th>
          <th scope="col">数据状态与来源</th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="row in evidence.rows" :key="row.asset">
          <td>{{ row.name || fundNames[row.asset] }} · {{ row.asset }}</td>
          <td>{{ row.unit_nav ?? "未取得" }}</td>
          <td>{{ row.nav_date || "未取得" }}</td>
          <td>
            {{
              row.nav_status === "ERROR" ? "来源异常" : label(row.nav_status)
            }}
            <a
              v-if="safeLink(row.source_url)"
              :href="safeLink(row.source_url)"
              target="_blank"
              rel="noopener noreferrer"
              >净值来源</a
            >
          </td>
        </tr>
      </tbody>
    </table>
  </div>
  <section
    v-if="evidence.records?.length"
    aria-label="基金预测证据"
    class="fund-records"
  >
    <div
      v-for="record in evidence.records"
      :key="record.source + ':' + record.id"
    >
      <strong
        >{{ fundNames[record.asset] }} ·
        {{ schemes[record.scheme] ?? record.scheme }}</strong
      >
      <p>
        {{ record.horizon }} 个有效净值观察 · 参考净值日
        {{ record.anchor_date || "未取得" }}
      </p>
      <p v-if="record.horizon === 5">
        预测上涨概率 {{ percent(record.probability_up) }}
      </p>
      <p v-else>预测净值涨跌幅 {{ percent(record.point_return) }}</p>
      <p v-if="record.evaluation_eligible && record.actual_return != null">
        实际净值涨跌幅 {{ percent(record.actual_return) }} · 到期净值日
        {{ record.actual_target_date || "未取得" }}
      </p>
      <p v-else>这条预测的到期结果尚未核实。</p>
      <p class="small muted">生成时间（北京）{{ time(record.generated_at) }}</p>
      <router-link
        target="_blank"
        rel="noopener"
        :to="{
          path: '/forecast',
          query: {
            asset: record.asset,
            target: record.horizon === 5 ? 'FUND_NAV_UP' : 'FUND_NAV_CHANGE',
            horizon: record.horizon,
            mode: 'REAL',
            view: 'analysis',
            record: record.source + ':' + record.id,
          },
        }"
        >{{ schemes[record.scheme] ?? record.scheme }} 原始预测记录
        ↗</router-link
      >
    </div>
  </section>
</template>

<style scoped>
.fund-records {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(100%, 230px), 1fr));
  gap: 12px;
  margin-top: 12px;
}
.fund-records > div {
  padding: 12px;
  font-size: 13px;
  background: #f7f9fb;
  border-radius: 7px;
}
.fund-records p {
  margin: 5px 0;
}
a {
  color: #087f8c;
}
</style>
