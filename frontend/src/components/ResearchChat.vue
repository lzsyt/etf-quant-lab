<script setup lang="ts">
import { ref } from "vue";
import { api, time } from "../api";
import { fundNames } from "../funds/client";
import type { FundContext, FundEvidence } from "../funds/research";
import FundResearchEvidence from "./FundResearchEvidence.vue";
import { companies, type StockEvidence } from "../stockResearch";
import StockResearchEvidence from "./StockResearchEvidence.vue";

const props = defineProps<{ goldOnly?: boolean }>();
const asset = ref("auto");
const watchPrices = ref<Record<string, string>>({});

type ModelName = "LIGHTGBM" | "XGBOOST";
const names = { LIGHTGBM: "LightGBM", XGBOOST: "XGBoost" };

interface GoldResponse {
  status: "OK" | "LIMITED" | "UNAVAILABLE";
  answer: string;
  context: Record<string, unknown>;
  evidence: {
    asset: string;
    target: string;
    horizon: number | null;
    mode: string;
    models: {
      model: ModelName;
      prediction: {
        id: string;
        source: string;
        generated_at: string | null;
        anchor_date: string | null;
      } | null;
      evaluation: { evaluated_samples: number | null } | null;
    }[];
  };
}

interface StockResponse {
  status: "OK" | "LIMITED";
  answer: string;
  context: { symbol?: string };
  evidence: StockEvidence;
}
interface FundResponse {
  status: "OK" | "LIMITED";
  answer: string;
  context: FundContext;
  evidence: FundEvidence;
}

type Turn =
  | { question: string; domain: "fund"; result: FundResponse }
  | { question: string; domain: "gold"; result: GoldResponse }
  | { question: string; domain: "stocks"; result: StockResponse };
const turns = ref<Turn[]>([]);
const draft = ref("");
const busy = ref(false);
const error = ref("");

/** 自动模式先识别明确标的或五股比较，否则保留最近一轮的研究范围。 */
function domainFor(question: string) {
  if (props.goldOnly || asset.value === "gold") return "gold";
  if (asset.value !== "auto")
    return Object.hasOwn(fundNames, asset.value) ? "fund" : "stocks";
  // 联接基金的简称含“黄金”，必须先识别基金身份，再匹配上金所黄金。
  if (
    Object.keys(fundNames).some((code) => question.includes(code)) ||
    /基金|净值|联接|债基|国开债|国开行|中债|华夏黄金|华泰柏瑞|(?:黄金|沪深\s*300).{0,6}(?:连接|ETF)/i.test(
      question,
    )
  )
    return "fund";
  if (
    /股票|五股|公司|观察价|腾讯|华域|adobe|adbe|招行|招商银行|中移动|中国移动|00700|600741|600036|00941/i.test(
      question,
    )
  )
    return "stocks";
  if (/黄金|金价|上金所|au99\.?99/i.test(question)) return "gold";
  return turns.value.at(-1)?.domain ?? "stocks";
}

/** 股票研究请求仅发送本次填写的观察价，空白项不参与比较。 */
function overrides() {
  const values: Record<string, string> = {};
  for (const { symbol, name } of companies) {
    const raw = watchPrices.value[symbol]?.trim();
    if (!raw) continue;
    if (!/^(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)$/.test(raw) || Number(raw) <= 0)
      throw new Error(name + "的观察价应为大于零的数值");
    values[symbol] = raw;
  }
  return values;
}

/** 每条回复保留自己的证据和上下文。明确切换资产类型时，从新类型的查询开始。 */
async function ask() {
  const question = draft.value.trim();
  if (busy.value || !question) return;
  busy.value = true;
  error.value = "";
  try {
    const previous = turns.value.at(-1);
    const domain = domainFor(question);
    if (domain === "gold") {
      const context =
        previous?.domain === "gold" ? previous.result.context : undefined;
      const result = await api<GoldResponse>("/gold/research/ask", {
        question,
        ...(context && { context }),
      });
      turns.value.push({ question, domain, result });
    } else if (domain === "fund") {
      const selected = asset.value === "auto" ? undefined : asset.value;
      // 手选切换到另一只基金时放弃旧记录；同一只的追问保留冻结预测的引用。
      const context =
        previous?.domain === "fund" &&
        (!selected || previous.result.context.asset === selected)
          ? previous.result.context
          : undefined;
      const result = await api<FundResponse>("/research/funds/ask", {
        question,
        ...(selected && { asset: selected }),
        ...(context && { context }),
      });
      turns.value.push({ question, domain, result });
    } else {
      const context =
        asset.value === "auto"
          ? previous?.domain === "stocks"
            ? previous.result.context
            : undefined
          : { symbol: asset.value };
      const watch_prices = overrides();
      const result = await api<StockResponse>("/research/stocks/ask", {
        question,
        ...(context && { context }),
        ...(Object.keys(watch_prices).length && { watch_prices }),
      });
      turns.value.push({ question, domain, result });
    }
    draft.value = "";
  } catch (cause) {
    error.value = cause instanceof Error ? cause.message : "研究问答请求失败";
  } finally {
    busy.value = false;
  }
}
</script>

<template>
  <section class="panel research-chat" aria-labelledby="research-title">
    <header class="panel-head">
      <div>
        <h2 id="research-title">
          {{ goldOnly ? "黄金研究问答" : "研究问答" }}
        </h2>
        <p v-if="goldOnly">
          上金所 Au99.99 · 63 个交易日 · 已保存的预测与到期评价
        </p>
      </div>
    </header>
    <article
      v-for="(turn, index) in turns"
      :key="index"
      class="research-turn"
      :data-testid="
        turn.domain === 'stocks'
          ? 'stock-research-answer'
          : turn.domain + '-research-answer'
      "
    >
      <h3>{{ turn.question }}</h3>
      <p v-if="turn.result.status !== 'OK'" class="research-status">
        {{ turn.result.status === "LIMITED" ? "证据有限" : "研究解读暂不可用" }}
      </p>
      <p class="research-answer">{{ turn.result.answer }}</p>
      <StockResearchEvidence
        v-if="turn.domain === 'stocks'"
        :evidence="turn.result.evidence"
      />
      <FundResearchEvidence
        v-else-if="turn.domain === 'fund'"
        :evidence="turn.result.evidence"
      />
      <div
        v-else-if="turn.result.evidence.models.length"
        class="research-evidence"
      >
        <div v-for="item in turn.result.evidence.models" :key="item.model">
          <div class="research-source">
            <strong>{{ names[item.model] }}</strong>
            <router-link
              v-if="item.prediction"
              target="_blank"
              rel="noopener"
              :aria-label="names[item.model] + ' 原始预测记录（新窗口）'"
              :to="{
                path: '/forecast',
                query: {
                  asset: turn.result.evidence.asset,
                  target: turn.result.evidence.target,
                  horizon: turn.result.evidence.horizon,
                  mode: turn.result.evidence.mode,
                  record: item.prediction.source + ':' + item.prediction.id,
                  view: 'analysis',
                },
              }"
              >原始记录 ↗</router-link
            >
          </div>
          <template v-if="item.prediction">
            <p>参考交易日 {{ item.prediction.anchor_date ?? "未记录" }}</p>
            <p>预测生成（北京）{{ time(item.prediction.generated_at) }}</p>
          </template>
          <p v-else>尚无对应预测记录</p>
          <p>
            已到期样本
            {{
              item.evaluation?.evaluated_samples == null
                ? "未取得"
                : item.evaluation.evaluated_samples + " 条"
            }}
          </p>
        </div>
      </div>
    </article>
    <form :aria-busy="busy" @submit.prevent="ask">
      <div v-if="!goldOnly" class="research-options">
        <label for="research-asset">研究范围</label>
        <select id="research-asset" v-model="asset" :disabled="busy">
          <option value="auto">自动识别</option>
          <option value="gold">黄金 · Au99.99</option>
          <optgroup label="场外基金">
            <option v-for="(name, code) in fundNames" :key="code" :value="code">
              {{ name }} · {{ code }}
            </option>
          </optgroup>
          <option
            v-for="company in companies"
            :key="company.symbol"
            :value="company.symbol"
          >
            {{ company.name }} · {{ company.symbol }}
          </option>
        </select>
        <details v-if="asset !== 'gold' && !Object.hasOwn(fundNames, asset)">
          <summary>填写本次观察价</summary>
          <div class="watch-inputs">
            <label v-for="company in companies" :key="company.symbol"
              >{{ company.name }}（{{ company.currency }}）
              <input
                v-model="watchPrices[company.symbol]"
                type="text"
                inputmode="decimal"
                placeholder="输入观察价"
                :disabled="busy"
              />
            </label>
          </div>
        </details>
      </div>
      <label for="gold-research-question">研究问题</label>
      <el-input
        id="gold-research-question"
        v-model="draft"
        type="textarea"
        :rows="2"
        :maxlength="1000"
        :disabled="busy"
        :placeholder="
          goldOnly
            ? '例如：Au99.99 未来 63 个交易日怎么看？'
            : '例如：招商银行最近一周相对大盘表现怎样，有哪些公告值得看？'
        "
      />
      <div class="research-actions">
        <span role="status" class="small muted">
          {{
            busy
              ? "正在查询证据并生成回答…"
              : turns.length
                ? "可继续追问上一轮的研究对象。"
                : ""
          }}
        </span>
        <el-button
          native-type="submit"
          type="primary"
          :loading="busy"
          :disabled="busy || !draft.trim()"
          >发送问题</el-button
        >
      </div>
      <el-alert
        v-if="error"
        type="error"
        :closable="false"
        :title="error"
        data-testid="gold-research-error"
      />
    </form>
  </section>
</template>

<style scoped>
.research-chat {
  max-width: 100%;
}
.research-turn {
  border-top: 1px solid #dce5ec;
  padding: 18px 0;
  overflow-wrap: anywhere;
}
.research-turn h3 {
  margin: 0 0 10px;
  font-size: 15px;
}
.research-answer {
  white-space: pre-wrap;
  line-height: 1.8;
}
.research-status {
  color: #805e17;
  font-size: 12px;
  margin-bottom: 6px;
}
.research-evidence {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(100%, 230px), 1fr));
  gap: 12px;
  margin-top: 12px;
}
.research-evidence > div {
  padding: 12px;
  background: #f7f9fb;
  border-radius: 7px;
}
.research-evidence p {
  font-size: 12px;
  color: #506576;
  line-height: 1.65;
}
.research-source,
.research-actions {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
}
.research-source {
  margin-bottom: 5px;
  font-size: 13px;
}
.research-source a {
  color: #087f8c;
  font-size: 12px;
}
.research-actions {
  margin: 10px 0;
}
.research-chat label {
  display: block;
  font-weight: 600;
  margin-bottom: 8px;
}
.research-options {
  margin-bottom: 16px;
}
.research-options select {
  max-width: 100%;
}
.research-options select,
.watch-inputs input {
  background: white;
  color: #253d4b;
  border: 1px solid #bdcdd5;
  border-radius: 6px;
  padding: 6px 9px;
  font: inherit;
}
.research-options details {
  margin-top: 10px;
}
.research-options summary {
  color: #087f8c;
  cursor: pointer;
  font-size: 13px;
}
.watch-inputs {
  display: flex;
  flex-wrap: wrap;
  gap: 8px 14px;
  padding-top: 12px;
}
.watch-inputs label {
  color: #486071;
  font-size: 12px;
}
.watch-inputs input {
  display: block;
  width: 128px;
  margin-top: 4px;
}
</style>
