package cn.etfquantlab.forecast;

import static org.assertj.core.api.Assertions.assertThat;

import cn.etfquantlab.api.QuantClient;
import cn.etfquantlab.api.Store;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import java.util.List;
import java.util.UUID;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.test.context.bean.override.mockito.MockitoBean;
import org.springframework.transaction.annotation.Transactional;

@SpringBootTest(properties = "etf.worker-delay=3600000")
@Transactional
class ForecastReadProjectionTest {
    @Autowired private Store store;
    @Autowired private ForecastService service;
    @MockitoBean private QuantClient quant;

    /** 混合模式、相同时间和大输入下，摘要分页逐字段兼容旧SQL，详情仍包含完整冻结材料。 */
    @Test
    void compactPagesPreserveOriginalResultsAndFullDetails() {
        assertThat(store.db.queryForObject("select current_database()", String.class))
                .isEqualTo("etf_quant_lab_test");
        UUID run = UUID.randomUUID();
        UUID item = UUID.randomUUID();
        store.db.update(
                "insert into forecast_run(id,business_key,status,request) values(?,?,'COMPLETED','{}')",
                run,
                "projection-" + run);
        store.db.update(
                "insert into forecast_run_item(id,run_id,asset,target,horizon,scheme,status,input_snapshot)"
                        + " values(?,?,'460300','FUND_NAV_UP',5,'FUND_LIGHTGBM','SUCCEEDED','{}')",
                item,
                run);
        for (int index = 0; index < 12; index++) {
            UUID id = UUID.randomUUID();
            ObjectNode details = store.json.createObjectNode();
            details.put("id", id.toString());
            details.put("mode", index % 2 == 0 ? "REAL" : "DEMO");
            details.put("role", "PREDICTOR");
            details.put("scheme", "FUND_LIGHTGBM");
            details.put("asset", "460300");
            details.put("generated_at", "2099-01-01T00:00:00Z");
            details.put("model_version", "ISOLATED_PROJECTION");
            details.put("data_cutoff", "2022-01-01T00:00:00Z");
            details.put("target_version", "FUND_NAV_UP_V1");
            details.put("anchor_date", "2022-01-01");
            details.putObject("output").put("probability_up", "0.6123456789");
            details.put("extension_field", "必须保留的历史扩展摘要");
            details.putObject("evidence").put("input", "冻结材料".repeat(20000));
            details.putObject("input_snapshot").put("marker", "完整历史输入");
            store.db.update(
                    "insert into forecast_result(id,item_id,run_id,asset,target,horizon,scheme,generated_at,details)"
                            + " values(?,?,?,'460300','FUND_NAV_UP',5,'FUND_LIGHTGBM','2099-01-01T00:00:00Z',?::jsonb)",
                    id,
                    item,
                    run,
                    store.encode(details));
        }
        ForecastService.Selection selection = service.selection("460300", "FUND_NAV_UP", 5, "REAL");
        // 使用优化前的完整SQL作为独立参照，覆盖分页顺序、字段缺失/null和数值精度。
        for (int offset : List.of(0, 2, 4, 100000)) {
            List<JsonNode> expected =
                    store.db.query(
                            "select jsonb_build_object('record',to_jsonb(p)||jsonb_build_object('details',"
                                    + "p.details-'evidence'-'input_snapshot'),'actual',a.details)::text"
                                    + " from forecast_result p left join lateral("
                                    + "select details from forecast_result_actual a"
                                    + " where a.forecast_id=p.id order by evaluated_at desc limit 1) a on true"
                                    + " where p.asset='460300' and p.target='FUND_NAV_UP' and p.horizon=5"
                                    + " and p.details->>'mode'='REAL'"
                                    + " order by p.generated_at desc,p.id desc limit 3 offset ?",
                            (rs, number) ->
                                    service.normalize(
                                            "unified", store.decode(rs.getString(1)), selection),
                            offset);
            JsonNode page =
                    store.json.valueToTree(
                            service.records("460300", "FUND_NAV_UP", 5, "REAL", 2, offset));
            assertThat(page.path("records"))
                    .isEqualTo(
                            store.json.valueToTree(
                                    expected.subList(0, Math.min(2, expected.size()))));
            assertThat(page.path("pagination").path("has_more").asBoolean())
                    .isEqualTo(expected.size() > 2);
        }
        JsonNode page =
                store.json.valueToTree(service.records("460300", "FUND_NAV_UP", 5, "REAL", 2, 0));
        JsonNode record = page.path("records").get(0);
        assertThat(record.has("evidence")).isFalse();
        assertThat(record.has("input_snapshot")).isFalse();
        JsonNode detail =
                service.detail(
                        "unified",
                        UUID.fromString(record.path("id").asText()),
                        "460300",
                        "FUND_NAV_UP",
                        5,
                        "REAL");
        assertThat(detail.path("evidence").path("input").asText()).hasSize(80000);
        assertThat(detail.path("input_snapshot").path("marker").asText()).isEqualTo("完整历史输入");
    }
}
