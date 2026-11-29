/** 基金研究只携带上轮的基金、净值观察期数和冻结记录身份。 */
export interface FundContext {
  asset?: string | null;
  horizon?: number | null;
  refs?: { source: string; id: string }[];
}

export interface FundEvidence {
  kind: "nav" | "forecast" | "review" | "clarify";
  rows?: {
    asset: string;
    name: string;
    nav_date: string | null;
    unit_nav: string | number | null;
    nav_status: string;
    source_url?: string | null;
  }[];
  records?: {
    asset: string;
    source: string;
    id: string;
    scheme: string;
    horizon: number;
    model_version: string | null;
    generated_at: string | null;
    anchor_date: string | null;
    point_return?: string | number | null;
    probability_up?: string | number | null;
    actual_return?: string | number | null;
    actual_target_date?: string | null;
    evaluation_eligible?: boolean;
    evaluation_reason?: string | null;
  }[];
}
