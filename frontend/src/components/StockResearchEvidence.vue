<script setup lang="ts">
import type { StockEvidence } from "../stockResearch";

defineProps<{ evidence: StockEvidence }>();
const quotes = {
  CURRENT: "有效收盘",
  STALE: "报价已过期",
  UNCONFIRMED: "时效未确认",
  UNAVAILABLE: "暂无报价",
};

/** 来源由服务端提供，仅生成 HTTP(S) 链接；缺少链接时仍保留证据和状态。 */
function sourceLink(url?: string | null) {
  try {
    const parsed = new URL(url || "");
    return ["http:", "https:"].includes(parsed.protocol)
      ? parsed.href
      : undefined;
  } catch {
    return undefined;
  }
}

/** 接口返回的是百分数或百分点；空值和真实的零在页面上分别呈现。 */
function change(value: number | null, unit = "%") {
  return value == null
    ? "未取得"
    : (value > 0 ? "+" : "") + value.toFixed(2) + unit;
}
</script>

<template>
  <section
    v-if="evidence.type !== 'clarify'"
    class="stock-evidence"
    aria-label="股票研究证据"
  >
    <p class="small muted">研究日期 {{ evidence.as_of }}</p>
    <template v-if="evidence.type === 'watchlist'">
      <div v-if="evidence.rows.length" class="stock-table">
        <table aria-label="五股观察价比较">
          <thead>
            <tr>
              <th>排名</th>
              <th>股票</th>
              <th>收盘价</th>
              <th>观察价</th>
              <th>距观察价</th>
              <th>报价日期与来源</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="row in evidence.rows" :key="row.symbol">
              <td>{{ row.rank ?? "—" }}</td>
              <th scope="row">
                {{ row.name
                }}<small>{{ row.symbol }} · {{ row.currency }}</small>
              </th>
              <td>{{ row.last_price ?? "未取得" }}</td>
              <td>
                {{ row.watch_price ?? "未设置"
                }}<small v-if="row.watch_source">{{ row.watch_source }}</small>
              </td>
              <td>{{ change(row.distance_pct) }}</td>
              <td>
                {{ row.quote_date || "日期未知" }}
                <small
                  >{{ quotes[row.quote_status] }}
                  <a
                    v-if="sourceLink(row.source_url)"
                    :href="sourceLink(row.source_url)"
                    target="_blank"
                    rel="noopener noreferrer"
                    >行情来源</a
                  ></small
                >
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <p v-if="evidence.rows.length" class="small muted">
        距离按（收盘价 − 观察价）÷ 收盘价计算，负值表示已低于观察价。
      </p>
    </template>
    <template v-else>
      <div v-for="row in evidence.rows" :key="row.symbol" class="stock-week">
        <strong>{{ row.name }} · {{ row.symbol }}</strong>
        <p>
          收盘 {{ row.last_price ?? "未取得" }} {{ row.currency }} ·
          {{ row.quote_date || "日期未知" }} · {{ quotes[row.quote_status] }}
          <a
            v-if="sourceLink(row.source_url)"
            :href="sourceLink(row.source_url)"
            target="_blank"
            rel="noopener noreferrer"
            >行情来源</a
          >
        </p>
        <p>
          比较期间 {{ row.start_date || "未知" }} 至
          {{ row.end_date || "未知" }}
        </p>
        <p>
          个股涨跌 {{ change(row.week_return) }} ·
          {{ row.benchmark_name || "市场基准" }}
          {{ change(row.benchmark_return) }} · 超额
          {{ change(row.excess_pp, " 个百分点") }}
          <a
            v-if="sourceLink(row.benchmark_url)"
            :href="sourceLink(row.benchmark_url)"
            target="_blank"
            rel="noopener noreferrer"
            >基准来源</a
          >
        </p>
      </div>
      <div v-if="evidence.notices" class="stock-notices">
        <strong>期间公告</strong>
        <a
          v-if="sourceLink(evidence.notices.source_url)"
          :href="sourceLink(evidence.notices.source_url)"
          target="_blank"
          rel="noopener noreferrer"
          >公告来源</a
        >
        <p v-if="evidence.notices.status === 'UNAVAILABLE'">
          公告来源暂不可用。
        </p>
        <p v-else-if="evidence.notices.status === 'PARTIAL'">
          公告仅部分覆盖。
        </p>
        <p v-else-if="!evidence.notices.items.length">
          该来源在查询期间未返回公告。
        </p>
        <ul v-if="evidence.notices.items.length">
          <li
            v-for="item in evidence.notices.items"
            :key="item.date + item.title"
          >
            <span>{{ item.date }}</span>
            <a
              v-if="sourceLink(item.url)"
              :href="sourceLink(item.url)"
              target="_blank"
              rel="noopener noreferrer"
              >{{ item.title }}</a
            >
            <span v-else>{{ item.title }}</span>
            <details v-if="item.highlight" class="notice-excerpt">
              <summary>
                原文摘录{{ item.page ? " · 第 " + item.page + " 页" : "" }}
              </summary>
              <blockquote>{{ item.highlight }}</blockquote>
            </details>
          </li>
        </ul>
      </div>
    </template>
  </section>
</template>

<style scoped>
.stock-evidence {
  margin-top: 14px;
  overflow-wrap: anywhere;
}
.stock-evidence a {
  color: #087f8c;
  text-decoration: underline;
}
.stock-table {
  overflow-x: auto;
  margin: 8px 0;
}
.stock-table table {
  width: 100%;
  border-collapse: collapse;
  text-align: left;
  font-size: 13px;
}
.stock-table th,
.stock-table td {
  padding: 8px;
  white-space: nowrap;
  border-bottom: 1px solid #e5ecf1;
}
.stock-table thead {
  background: #f7f9fb;
  color: #506576;
}
.stock-table small {
  display: block;
  color: #506576;
  font-weight: 400;
}
.stock-week,
.stock-notices {
  margin-top: 10px;
  padding: 12px;
  background: #f7f9fb;
  border-radius: 7px;
  line-height: 1.8;
  font-size: 13px;
}
.stock-notices > a {
  margin-left: 12px;
}
.stock-notices ul {
  list-style: none;
  padding: 0;
}
.stock-notices li span:first-child {
  color: #506576;
  margin-right: 9px;
}
.notice-excerpt {
  margin: 2px 0 5px 0;
}
.notice-excerpt summary {
  cursor: pointer;
  color: #506576;
}
.notice-excerpt blockquote {
  margin: 5px 0;
  padding: 0 9px;
  border-left: 2px solid #b0c8ce;
}
</style>
