package cn.etfquantlab.fund;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;

import cn.etfquantlab.api.Store;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import java.sql.Date;
import java.sql.Timestamp;
import java.time.Instant;
import java.time.LocalDate;
import java.util.List;
import java.util.UUID;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.transaction.annotation.Transactional;

/** 在隔离库验证最新净值、两种模型和同条到期评价的读取口径。 */
@SpringBootTest(properties = "etf.worker-delay=3600000")
@Transactional
class FundChatEvidenceTest {
    @Autowired private Store store;
    @Autowired private FundChatEvidence evidence;

    /** 所有人工观测仅写入测试数据库，测试完成后回滚。 */
    @BeforeEach
    void isolatedDatabase() {
        assertThat(store.db.queryForObject("select current_database()", String.class))
                .isEqualTo("etf_quant_lab_test");
    }

    /** 取最新修订的单位净值，与该条观测的原始地址一起返回。 */
    @Test
    void navUsesLatestPublishedRevision() {
        LocalDate day = LocalDate.now();
        for (int revision = 1; revision <= 2; revision++) {
            ObjectNode row =
                    store.json
                            .createObjectNode()
                            .put("unit_nav", "1.000" + revision)
                            .put("source_url", "https://example.org/nav/" + revision)
                            .put("nav_date", day.toString());
            store.db.update(
                    """
                    insert into fund_nav_observation(id,fund_code,nav_date,unit_nav,first_observed_at,
                      fetched_at,provider,revision,revision_hash,quality_status,nature,details)
                    values(?,'008701',?,?::numeric,now(),now(),'FIXTURE',?,?,'VALID','REAL',?::jsonb)
                    """,
                    UUID.randomUUID(),
                    Date.valueOf(day),
                    row.path("unit_nav").asText(),
                    revision,
                    UUID.randomUUID().toString(),
                    store.encode(row));
        }
        JsonNode result = evidence.nav(List.of("008701", "007169")).path("rows");
        assertThat(result).hasSize(2);
        assertThat(result.get(0).path("unit_nav").asText()).isEqualTo("1.0002");
        assertThat(result.get(0).path("source_url").asText())
                .isEqualTo("https://example.org/nav/2");
        assertThat(result.get(1).path("asset").asText()).isEqualTo("007169");
        assertThatThrownBy(() -> evidence.nav(List.of("518850")))
                .isInstanceOf(IllegalArgumentException.class);
    }

    /** 初次读取双方预测，复盘按可评价资格选择；锁定原记录的追问不会改用更老的已到期记录。 */
    @Test
    void separatesCurrentPredictionFromMatureOutcomeAndPinsTheSource() {
        UUID good = nativeForecast("lightgbm", "2025-01-02T13:00:00Z", "0.045");
        UUID late = nativeForecast("lightgbm", "2025-04-01T13:00:00Z", "0.5");
        UUID latest = nativeForecast("lightgbm", "2025-05-01T13:00:00Z", null);
        UUID xgb = nativeForecast("xgboost", "2025-04-21T13:00:00Z", null);
        nativeForecast("other_algorithm", "2025-06-01T13:00:00Z", null);
        JsonNode current = evidence.forecasts("460300", 20, null, null, false).path("records");
        assertThat(current).hasSize(2);
        assertThat(current.get(0).path("id").asText()).isEqualTo(latest.toString());
        assertThat(current.get(1).path("id").asText()).isEqualTo(xgb.toString());
        JsonNode review = evidence.forecasts("460300", 20, null, null, true).path("records");
        JsonNode mature = find(review, "FUND_LIGHTGBM");
        assertThat(mature.path("id").asText()).isEqualTo(good.toString());
        assertThat(mature.path("actual_return").asText()).isEqualTo("0.045");
        assertThat(mature.path("actual_target_date").asText()).isEqualTo("2025-03-01");
        assertThat(find(review, "FUND_XGBOOST").path("actual_return").isNull()).isTrue();
        JsonNode pinned =
                evidence.forecasts("460300", 20, "fund", late, true).path("records").get(0);
        assertThat(pinned.path("id").asText()).isEqualTo(late.toString());
        assertThat(pinned.path("evaluation_eligible").asBoolean()).isFalse();
        assertThat(pinned.path("actual_return").isNull()).isTrue();
        assertThat(evidence.forecasts("007169", 20, "fund", good, true).path("records")).isEmpty();
        assertThat(evidence.forecasts("460300", 60, "fund", good, true).path("records")).isEmpty();
        assertThat(evidence.forecasts("460300", 20, "unified", good, true).path("records"))
                .isEmpty();
    }

    /** 五期统一表只取真实、已冻结、独立且有概率的结果。 */
    @Test
    void shortHorizonKeepsProbabilityAndIndependentRole() {
        UUID id = unified("REAL", "PREDICTOR", "FROZEN", "0.61");
        unified("REAL", "EXPLAINER", "FROZEN", "0.9");
        unified("DEMO", "PREDICTOR", "FROZEN", "0.8");
        unified("REAL", "PREDICTOR", "ABSTAINED", "0.7");
        JsonNode rows = evidence.forecasts("008701", 5, null, null, false).path("records");
        assertThat(rows).hasSize(1);
        assertThat(rows.get(0).path("id").asText()).isEqualTo(id.toString());
        assertThat(rows.get(0).path("probability_up").asText()).isEqualTo("0.61");
        assertThat(rows.get(0).path("point_return").isNull()).isTrue();
        assertThat(evidence.forecasts("008701", 5, "fund", id, true).path("records")).isEmpty();
        assertThat(evidence.forecasts("008701", 5, "unified", id, true).path("records")).hasSize(1);
    }

    /** 查找指定模型的事实，避免把两个模型的不同记录误比为同一模型。 */
    private JsonNode find(JsonNode rows, String scheme) {
        for (JsonNode row : rows) {
            if (scheme.equals(row.path("scheme").asText())) return row;
        }
        throw new AssertionError(scheme);
    }

    /** 构造原生20期预测。实际日期相同，期后生成的记录应被原评价门禁排除。 */
    private UUID nativeForecast(String algorithm, String generated, String actual) {
        UUID id = UUID.randomUUID();
        ObjectNode details =
                store.json
                        .createObjectNode()
                        .put("nature", "REAL")
                        .put("algorithm", algorithm)
                        .put("model_version_id", "TEST-V1")
                        .put("target_version", "fund-nav-change-20-60-v1")
                        .put("horizon_unit", "FUND_NAV_OBSERVATIONS")
                        .put("capability", "RETURN_POINT")
                        .put("anchor_date", "2025-01-01")
                        .put("input_cutoff_at", "2025-01-01T13:00:00Z")
                        .put("data_snapshot_id", "test-snapshot");
        details.putArray("points")
                .addObject()
                .put("point_return", "0.02")
                .put("target_date", "2025-02-20");
        store.db.update(
                """
                insert into fund_forecast(id,fund_code,business_key,horizon,generated_at,details)
                values(?,'460300',?,20,?,?::jsonb)
                """,
                id,
                id.toString(),
                Timestamp.from(Instant.parse(generated)),
                store.encode(details));
        if (actual != null) {
            ObjectNode a =
                    store.json
                            .createObjectNode()
                            .put("actual_target_date", "2025-03-01")
                            .put("actual_return", actual)
                            .put("evaluation_status", "EVALUATED");
            store.db.update(
                    "insert into fund_forecast_evaluation(id,forecast_id,details) values(?,?,?::jsonb)",
                    UUID.randomUUID(),
                    id,
                    store.encode(a));
        }
        return id;
    }

    /** 构造统一表的5期概率预测与干扰记录。 */
    private UUID unified(String mode, String role, String status, String probability) {
        UUID run = UUID.randomUUID();
        UUID item = UUID.randomUUID();
        UUID id = UUID.randomUUID();
        store.db.update(
                "insert into forecast_run(id,business_key,status,request) values(?,?,'COMPLETED','{}')",
                run,
                run.toString());
        store.db.update(
                """
                insert into forecast_run_item(id,run_id,asset,target,horizon,scheme,
                    status,input_snapshot)
                values(?,?,'008701','FUND_NAV_UP',5,'FUND_XGBOOST','SUCCEEDED','{}')
                """,
                item,
                run);
        ObjectNode details =
                store.json
                        .createObjectNode()
                        .put("mode", mode)
                        .put("role", role)
                        .put("status", status)
                        .put("scheme", "FUND_XGBOOST")
                        .put("model_version", "TEST-V2")
                        .put("target_version", "fund-nav-up-5-v1")
                        .put("anchor_date", "2025-01-01")
                        .put("data_cutoff", "2025-01-01T00:00:00Z");
        details.putObject("output").put("probability_up", probability);
        store.db.update(
                """
                insert into forecast_result(id,item_id,run_id,asset,target,horizon,scheme,
                                            generated_at,details)
                values(?,?,?,'008701','FUND_NAV_UP',5,'FUND_XGBOOST','2025-01-02T13:00:00Z',?::jsonb)
                """,
                id,
                item,
                run,
                store.encode(details));
        return id;
    }
}
