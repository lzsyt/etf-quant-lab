package cn.etfquantlab.gold;

import cn.etfquantlab.api.QuantClient;
import cn.etfquantlab.forecast.ForecastService;
import com.fasterxml.jackson.annotation.JsonInclude;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ObjectNode;
import java.time.LocalDate;
import java.time.ZoneId;
import java.util.List;
import java.util.Map;
import java.util.UUID;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RestController;

/** 网页研究问答沿用现有会话与CSRF，固定读真实黄金事实；客户端只能传问题及上一轮对象引用。 */
@RestController
public class GoldResearchController {
    private static final List<String> MODELS = List.of("LIGHTGBM", "XGBOOST");
    private static final String ASSET = "Au99.99";
    private static final String TARGET = "GOLD_BENCHMARK_RETURN";
    private final ForecastService forecasts;
    private final QuantClient quant;
    private final ObjectMapper json;

    /** 注入已有业务读服务和单次内部调用客户端。 */
    public GoldResearchController(ForecastService forecasts, QuantClient quant, ObjectMapper json) {
        this.forecasts = forecasts;
        this.quant = quant;
        this.json = json;
    }

    public record Question(String question, Context context) {}

    @JsonInclude(JsonInclude.Include.NON_NULL)
    public record Context(
            String asset,
            Integer horizon,
            String model,
            String scope,
            String intent,
            Map<String, Reference> records) {}

    public record Reference(String source, UUID id) {}

    /** 黄金研究首版读取两种量化模型的冻结结果，保留研究记录的原始口径。 */
    @PostMapping("/api/gold/research/ask")
    public JsonNode ask(@RequestBody Question request) {
        if (request == null
                || request.question() == null
                || request.question().isBlank()
                || request.question().length() > 1000) {
            throw new IllegalArgumentException("问题长度应为1至1000个字符");
        }
        Context context = request.context();
        validateContext(context);
        ObjectNode payload = json.createObjectNode();
        payload.put("question", request.question().strip());
        if (context != null) {
            payload.set("context", json.valueToTree(context));
        }
        ObjectNode evidence = payload.putObject("evidence");
        evidence.put("asset", ASSET);
        evidence.put("target", TARGET);
        evidence.put("horizon", 63);
        evidence.put("mode", "REAL");
        evidence.put("as_of", LocalDate.now(ZoneId.of("Asia/Shanghai")).toString());
        var models = evidence.putArray("models");
        JsonNode groups = null;
        for (String model : MODELS) {
            Reference pinned =
                    context == null || context.records() == null
                            ? null
                            : context.records().get(model);
            JsonNode prediction =
                    forecasts.goldResearchPrediction(
                            model,
                            pinned == null ? null : pinned.source(),
                            pinned == null ? null : pinned.id());
            ObjectNode item = models.addObject();
            item.put("model", model);
            item.set("prediction", prediction);
            item.putNull("evaluation");
            if (!prediction.isNull()) {
                // 同一请求复用一次已有评分；精确按本记录的协议和模型版本挑选，杜绝借用旧版准确率。
                if (groups == null) {
                    groups =
                            json.valueToTree(
                                    forecasts.evaluations(ASSET, TARGET, 63, "REAL").get("groups"));
                }
                item.set("evaluation", evaluation(groups, model, prediction));
            }
        }
        // 超时由既有 QuantClient 的180秒单次请求处理，不重试含模型调用的问答。
        return quant.post("/gold/research/ask", payload);
    }

    /** 上轮上下文仅允许携带研究对象和冻结主键；价格、模型输出及评价全部由本机重新查证。 */
    private void validateContext(Context context) {
        if (context == null) return;
        if ((context.asset() != null && !ASSET.equals(context.asset()))
                || (context.horizon() != null && context.horizon() != 63)
                || (context.model() != null && !MODELS.contains(context.model()))
                || (context.scope() != null
                        && !List.of("gold63", "other_period", "other_asset")
                                .contains(context.scope()))
                || (context.intent() != null
                        && !List.of("forecast", "accuracy", "compare", "explain", "value")
                                .contains(context.intent()))) {
            throw new IllegalArgumentException("黄金研究上下文不受支持");
        }
        if (context.records() == null) return;
        for (var entry : context.records().entrySet()) {
            Reference ref = entry.getValue();
            if (!MODELS.contains(entry.getKey())
                    || ref == null
                    || ref.id() == null
                    || ref.source() == null
                    || !List.of("gold", "unified").contains(ref.source())) {
                throw new IllegalArgumentException("黄金预测记录引用无效");
            }
        }
    }

    /** 独立保留命中率、概率误差和区间覆盖各自的实际分母；没有当前制品的到期证据时返回空。 */
    private JsonNode evaluation(JsonNode groups, String model, JsonNode prediction) {
        for (JsonNode group : groups) {
            if (!prediction
                    .path("target_version")
                    .asText()
                    .equals(group.path("target_version").asText())) {
                continue;
            }
            for (JsonNode individual : group.path("individuals")) {
                if (("GOLD_" + model).equals(individual.path("scheme").asText())
                        && prediction
                                .path("model_version")
                                .asText()
                                .equals(individual.path("model_version").asText())) {
                    ObjectNode result = json.createObjectNode();
                    result.set("evaluated_samples", individual.get("evaluated_samples"));
                    for (String field :
                            List.of(
                                    "direction_accuracy",
                                    "point_samples",
                                    "probability_samples",
                                    "probability_direction_accuracy",
                                    "brier",
                                    "interval_samples",
                                    "interval_coverage")) {
                        result.set(field, individual.path("metrics").get(field));
                    }
                    return result;
                }
            }
        }
        return json.nullNode();
    }
}
