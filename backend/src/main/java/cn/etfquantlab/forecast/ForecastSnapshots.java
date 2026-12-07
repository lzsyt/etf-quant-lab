package cn.etfquantlab.forecast;

import cn.etfquantlab.api.Store;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import java.util.List;
import java.util.UUID;

/** 统一预测的不可变共享输入；执行项只保留引用和该项独有的少量补充输入。 */
final class ForecastSnapshots {
    private final Store store;

    /** 复用领域数据库连接，快照与执行项由调用方在同一事务内提交。 */
    ForecastSnapshots(Store store) {
        this.store = store;
    }

    /** 每个资产、目标、期限组合保存一次完整输入，数据库触发器禁止随后覆写或删除。 */
    UUID save(JsonNode snapshot) {
        UUID id = UUID.randomUUID();
        store.db.update(
                "insert into forecast_input_snapshot(id,snapshot) values(?,?::jsonb)",
                id,
                store.encode(snapshot));
        return id;
    }

    /** 只按已经绑定的不可变ID取回当时输入，引用缺失必须报错，不能用最新资料顶替。 */
    ObjectNode load(String id) {
        List<JsonNode> found =
                store.db.query(
                        "select snapshot::text from forecast_input_snapshot where id=?",
                        (rs, n) -> store.decode(rs.getString(1)),
                        UUID.fromString(id));
        if (found.isEmpty()) throw new IllegalStateException("FORECAST_INPUT_SNAPSHOT_MISSING");
        return (ObjectNode) found.get(0);
    }

    /** 结果只保存输入位置；旧执行项没有共享引用时继续保留原有内联证据格式。 */
    void reference(ObjectNode evidence, JsonNode item, JsonNode input) {
        if (!item.hasNonNull("shared_snapshot_id")) {
            evidence.set("input", input);
            return;
        }
        ObjectNode reference = evidence.putObject("input_ref");
        reference.set("snapshot_id", item.path("shared_snapshot_id"));
        reference.set("scheme", item.path("scheme"));
    }

    /** 仅详情或资讯解释按需还原证据，列表已裁剪evidence，不会逐行加载大快照。 */
    void restoreEvidence(ObjectNode result) {
        JsonNode evidence = result.path("evidence");
        JsonNode reference = evidence.path("input_ref");
        if (!reference.isObject()) return;
        JsonNode snapshot = load(reference.path("snapshot_id").asText());
        String scheme = reference.path("scheme").asText();
        JsonNode input =
                List.of("DEEPSEEK", "GPT").contains(scheme)
                        ? snapshot.path("news_request")
                        : snapshot.path("quant_requests").path(scheme);
        if (input.isMissingNode())
            throw new IllegalStateException("FORECAST_INPUT_SECTION_MISSING");
        ((ObjectNode) evidence).set("input", input);
    }
}
