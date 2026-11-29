/** 五个股票代码固定到具体市场，报价和观察价均使用该市场币种。 */
export const companies = [
  { symbol: "00700.HK", name: "腾讯控股", currency: "HKD" },
  { symbol: "600741.SH", name: "华域汽车", currency: "CNY" },
  { symbol: "ADBE", name: "Adobe", currency: "USD" },
  { symbol: "600036.SH", name: "招商银行", currency: "CNY" },
  { symbol: "00941.HK", name: "中国移动", currency: "HKD" },
] as const;

type QuoteStatus = "CURRENT" | "STALE" | "UNCONFIRMED" | "UNAVAILABLE";
export interface StockRow {
  symbol: string;
  name: string;
  currency: string;
  last_price: number | null;
  quote_date: string | null;
  quote_status: QuoteStatus;
  source_url: string | null;
  watch_price: string | number | null;
  watch_source: "本次输入" | null;
  distance_pct: number | null;
  rank: number | null;
  week_return: number | null;
  benchmark_name: string | null;
  benchmark_return: number | null;
  excess_pp: number | null;
  start_date: string | null;
  end_date: string | null;
  benchmark_url: string | null;
}
export interface StockEvidence {
  type: "weekly" | "watchlist" | "clarify";
  as_of: string;
  rows: StockRow[];
  notices?: {
    status: "OK" | "UNAVAILABLE" | "PARTIAL";
    items: {
      date: string;
      title: string;
      url: string | null;
      highlight?: string | null;
      page?: number | null;
    }[];
    source_url: string | null;
  } | null;
}
