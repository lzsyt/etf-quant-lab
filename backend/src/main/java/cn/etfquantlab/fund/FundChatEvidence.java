package cn.etfquantlab.fund;

import cn.etfquantlab.forecast.ForecastService;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ArrayNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import java.util.List;
import java.util.UUID;
import org.springframework.stereotype.Service;
import org.springframework.transaction.annotation.Transactional;

/** 场外基金问答从已入库的净值、量化预测和对应评价中提取展示字段。 */
@Service
@Transactional(readOnly = true)
public class FundChatEvidence {
    private final FundResearchService funds;
    private final ForecastService forecasts;
    private final ObjectMapper json;

    /** 复用基金正式净值与预测工作台的读模型。 */
    public FundChatEvidence(
            FundResearchService funds, ForecastService forecasts, ObjectMapper json) {
        this.funds = funds;
        this.forecasts = forecasts;
        this.json = json;
    }

    /** 按问答选择顺序返回基金的最新净值、真实来源和时效。 */
    public ObjectNode nav(List<String> codes) {
        ObjectNode evidence = json.createObjectNode();
        ArrayNode rows = evidence.putArray("rows");
        for (String code : codes) {
            funds.requireCode(code);
            rows.add(funds.latestNavEvidence(code));
        }
        return evidence;
    }

    /** 首问取每个算法的冻结预测或到期评价，带原引用时只读该条预测的实际表现。 */
    public ObjectNode forecasts(
            String asset, int horizon, String source, UUID recordId, boolean review) {
        funds.requireCode(asset);
        ObjectNode evidence = json.createObjectNode();
        ArrayNode rows = evidence.putArray("records");
        for (JsonNode record :
                forecasts.fundResearchPredictions(asset, horizon, source, recordId, review)) {
            ObjectNode row = rows.addObject();
            row.put("asset", asset);
            for (String field :
                    List.of(
                            "source",
                            "id",
                            "scheme",
                            "model_version",
                            "generated_at",
                            "anchor_date",
                            "evaluation_reason")) {
                row.set(field, record.get(field));
            }
            JsonNode output = record.path("output");
            row.set("point_return", output.get("point_return"));
            row.set("probability_up", output.get("probability_up"));
            JsonNode actual = record.path("evaluation");
            String actualDay =
                    actual.path("actual_target_date")
                            .asText(actual.path("target_date").asText(null));
            boolean eligible =
                    record.path("evaluation_eligible").asBoolean()
                            && actualDay != null
                            && actual.hasNonNull("actual_return");
            row.put("evaluation_eligible", eligible);
            row.set("evaluation_status", actual.get("status"));
            row.put("actual_target_date", eligible ? actualDay : null);
            row.set("actual_return", eligible ? actual.get("actual_return") : null);
        }
        return evidence;
    }
}
