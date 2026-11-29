package cn.etfquantlab;

import static org.assertj.core.api.Assertions.assertThat;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.eq;
import static org.mockito.Mockito.verifyNoInteractions;
import static org.mockito.Mockito.when;
import static org.springframework.security.test.web.servlet.request.SecurityMockMvcRequestPostProcessors.csrf;
import static org.springframework.security.test.web.servlet.request.SecurityMockMvcRequestPostProcessors.user;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.post;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.jsonPath;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

import cn.etfquantlab.agent.AgentTokenService;
import cn.etfquantlab.api.QuantClient;
import cn.etfquantlab.api.Store;
import cn.etfquantlab.forecast.ForecastService;
import com.fasterxml.jackson.databind.JsonNode;
import java.util.UUID;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.autoconfigure.web.servlet.AutoConfigureMockMvc;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.http.MediaType;
import org.springframework.test.context.bean.override.mockito.MockitoBean;
import org.springframework.test.web.servlet.MockMvc;
import org.springframework.transaction.annotation.Transactional;

@SpringBootTest(properties = "etf.worker-delay=3600000")
@AutoConfigureMockMvc
@Transactional
class GoldResearchHttpTest {
    private static final String PATH = "/api/gold/research/ask";
    @Autowired private Store store;
    @Autowired private ForecastService forecasts;
    @Autowired private MockMvc mvc;
    @MockitoBean private QuantClient quant;
    @MockitoBean private AgentTokenService tokens;

    /** 验证、训练和用户实际数据严格隔离。 */
    @BeforeEach
    void requireTestDatabase() {
        assertThat(store.db.queryForObject("select current_database()", String.class))
                .isEqualTo("etf_quant_lab_test");
    }

    /** 前端问答只能依靠网页登录和CSRF，现有只读令牌不能发起模型调用。 */
    @Test
    void rejectsAnonymousBearerAndInvalidScope() throws Exception {
        String body = "{\"question\":\"黄金呢？\"}";
        mvc.perform(post(PATH).with(csrf()).contentType(MediaType.APPLICATION_JSON).content(body))
                .andExpect(status().isUnauthorized());
        mvc.perform(
                        post(PATH)
                                .with(user("admin"))
                                .contentType(MediaType.APPLICATION_JSON)
                                .content(body))
                .andExpect(status().isForbidden());
        when(tokens.valid("isolated-token")).thenReturn(true);
        mvc.perform(
                        post(PATH)
                                .with(csrf())
                                .header("Authorization", "Bearer isolated-token")
                                .contentType(MediaType.APPLICATION_JSON)
                                .content(body))
                .andExpect(status().isForbidden());
        mvc.perform(
                        post(PATH)
                                .with(user("admin"))
                                .with(csrf())
                                .contentType(MediaType.APPLICATION_JSON)
                                .content("{\"question\":\"准吗\",\"context\":{\"horizon\":126}}"))
                .andExpect(status().isBadRequest());
        verifyNoInteractions(quant);
    }

    /** 首次提问没有上一轮引用，缺少真实记录时保留空证据，不让前端构造量化结果。 */
    @Test
    void firstQuestionWithNoPredictionsHasNoPreviousContext() throws Exception {
        when(quant.post(eq("/gold/research/ask"), any())).thenAnswer(call -> call.getArgument(1));
        mvc.perform(
                        post(PATH)
                                .with(user("admin"))
                                .with(csrf())
                                .contentType(MediaType.APPLICATION_JSON)
                                .content("{\"question\":\"黄金未来63个交易日怎么走？\"}"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.context").doesNotExist())
                .andExpect(jsonPath("$.evidence.models.length()").value(2))
                .andExpect(jsonPath("$.evidence.models[0].prediction").isEmpty())
                .andExpect(jsonPath("$.evidence.models[1].evaluation").isEmpty());
    }

    /** 模拟旧模型、不同来源与尚未到期的新制品，查询旧记录不能挪用其他模型的分数。 */
    @Test
    void pinsModelVersionAndReportsItsOwnMatureSamples() throws Exception {
        UUID earlier = nativePrediction("lightgbm", "old-model", "2024-01-01", true);
        nativePrediction("lightgbm", "new-model", "2024-03-01", false);
        UUID xg = nativePrediction("xgboost", "xg-model", "2024-01-02", false);
        assertThat(
                        forecasts
                                .goldResearchPrediction("LIGHTGBM", null, null)
                                .path("model_version")
                                .asText())
                .isEqualTo("new-model");
        assertThat(forecasts.goldResearchPrediction("XGBOOST", "gold", earlier).isNull()).isTrue();
        assertThat(forecasts.goldResearchPrediction("LIGHTGBM", "unified", earlier).isNull())
                .isTrue();
        when(quant.post(eq("/gold/research/ask"), any())).thenAnswer(call -> call.getArgument(1));
        String request =
                """
                {"question":"它过去准吗","context":{"model":"LIGHTGBM","records":{"LIGHTGBM":{"source":"gold","id":"%s"}}},
                 "evidence":{"models":["伪造预测"]}}
                """
                        .formatted(earlier);
        mvc.perform(
                        post(PATH)
                                .with(user("admin"))
                                .with(csrf())
                                .contentType(MediaType.APPLICATION_JSON)
                                .content(request))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.evidence.asset").value("Au99.99"))
                .andExpect(jsonPath("$.evidence.models.length()").value(2))
                .andExpect(jsonPath("$.evidence.models[0].prediction.id").value(earlier.toString()))
                .andExpect(
                        jsonPath("$.evidence.models[0].prediction.model_version")
                                .value("old-model"))
                .andExpect(jsonPath("$.evidence.models[0].evaluation.evaluated_samples").value(1))
                .andExpect(jsonPath("$.evidence.models[0].evaluation.direction_accuracy").value(1))
                .andExpect(jsonPath("$.evidence.models[1].prediction.id").value(xg.toString()));
    }

    /** 建立原生冻结预测夹具，按需追加到期实际值，保留不可变约束。 */
    private UUID nativePrediction(String algorithm, String version, String date, boolean matured) {
        UUID id = UUID.randomUUID();
        store.db.update(
                "insert into gold_model(model_id,horizon,details) values(?,63,'{}')", version);
        String facts =
                """
                {"algorithm":"%s","label_version":"SGE_CLOSE_RETURN_63_126_V1",
                 "data_cutoff":"%sT08:00:00Z","target_date":"2024-06-01","median_return":0.08,
                 "input_snapshot":{"observations_sha256":"frozen-observation-id"}}
                """
                        .formatted(algorithm, date);
        store.db.update(
                """
                insert into gold_prediction(id,business_key,horizon,model_id,reference_date,generated_at,details)
                values(?,?,63,?,?::date,?::timestamptz,?::jsonb)
                """,
                id,
                id.toString(),
                version,
                date,
                date + "T09:00:00Z",
                facts);
        if (matured) {
            store.db.update(
                    """
                    insert into gold_actual(prediction_id,details) values(?,
                    '{"actual_target_date":"2024-06-01","actual_return":0.06,"status":"MATURED"}')
                    """,
                    id);
        }
        return id;
    }

    /** 最新预测可来自统一表，同时排除新生成的模拟数据与缺少数值的冻结记录。 */
    @Test
    void latestUsesRealUnifiedAndSkipsUnusableRows() {
        UUID run = UUID.randomUUID();
        UUID item = UUID.randomUUID();
        store.db.update(
                "insert into forecast_run(id,business_key,status,request) values(?,?,'COMPLETED','{}')",
                run,
                run.toString());
        store.db.update(
                """
                insert into forecast_run_item(id,run_id,asset,target,horizon,scheme,status,input_snapshot)
                values(?,?,'Au99.99','GOLD_BENCHMARK_RETURN',63,'GOLD_LIGHTGBM','SUCCEEDED','{}')
                """,
                item,
                run);
        UUID good = null;
        for (int n = 0; n < 3; n++) {
            UUID id = UUID.randomUUID();
            if (n == 0) good = id;
            String date = "2024-05-0" + (n + 1);
            String details =
                    """
                    {"mode":"%s","asset":"Au99.99","target":"GOLD_BENCHMARK_RETURN","horizon":63,
                     "role":"PREDICTOR","status":"FROZEN","scheme":"GOLD_LIGHTGBM","model_version":"unified-gold",
                     "target_version":"SGE_CLOSE_RETURN_63_126_V1","anchor_date":"%s","data_cutoff":"%sT08:00:00Z",
                     "output":{"point_return":%s},"evidence":{"input":"private-marker"}}
                    """
                            .formatted(
                                    n == 1 ? "DEMO" : "REAL", date, date, n == 2 ? "null" : "0.02");
            store.db.update(
                    """
                    insert into forecast_result(id,item_id,run_id,asset,target,horizon,scheme,generated_at,details)
                    values(?,?,?,'Au99.99','GOLD_BENCHMARK_RETURN',63,'GOLD_LIGHTGBM',?::timestamptz,?::jsonb)
                    """,
                    id,
                    item,
                    run,
                    date + "T09:00:00Z",
                    details);
        }
        JsonNode result = forecasts.goldResearchPrediction("LIGHTGBM", null, null);
        assertThat(result.path("id").asText()).isEqualTo(good.toString());
        assertThat(result.toString()).doesNotContain("private-marker");
        assertThat(forecasts.goldResearchPrediction("XGBOOST", null, null).isNull()).isTrue();
    }
}
