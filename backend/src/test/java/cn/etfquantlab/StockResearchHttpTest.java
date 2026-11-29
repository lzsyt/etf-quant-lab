package cn.etfquantlab;

import static org.assertj.core.api.Assertions.assertThat;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.eq;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.verifyNoInteractions;
import static org.mockito.Mockito.when;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.post;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.jsonPath;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

import cn.etfquantlab.api.ApiErrors;
import cn.etfquantlab.api.QuantClient;
import cn.etfquantlab.research.StockResearchController;
import com.fasterxml.jackson.databind.ObjectMapper;
import java.math.BigDecimal;
import org.junit.jupiter.api.Test;
import org.springframework.http.MediaType;
import org.springframework.test.web.servlet.MockMvc;
import org.springframework.test.web.servlet.setup.MockMvcBuilders;

/** 验证网页与研究服务间的参数口径，包括首次查询及手动观察价精度。 */
class StockResearchHttpTest {
    private final QuantClient quant = mock(QuantClient.class);
    private final MockMvc mvc =
            MockMvcBuilders.standaloneSetup(new StockResearchController(quant))
                    .setControllerAdvice(new ApiErrors())
                    .build();

    /** 手动输入的观察价按精确小数传递；未填写时转发空集合。 */
    @Test
    void forwardsOnlyResearchInputs() throws Exception {
        when(quant.post(eq("/research/stocks/ask"), any()))
                .thenAnswer(
                        call -> {
                            StockResearchController.Question q = call.getArgument(1);
                            if (q.context() == null) {
                                assertThat(q.watchPrices()).isEmpty();
                            } else {
                                assertThat(q.context().symbol()).isEqualTo("600036.SH");
                                assertThat(q.watchPrices().get("600036.SH"))
                                        .isEqualByComparingTo(new BigDecimal("12.345678"));
                            }
                            return new ObjectMapper().createObjectNode().put("status", "OK");
                        });
        for (String body :
                new String[] {
                    "{\"question\":\"哪只最接近观察价？\"}",
                    "{\"question\":\"它离观察价多远？\",\"context\":{\"symbol\":\"600036.SH\"},"
                            + "\"watch_prices\":{\"600036.SH\":\"12.345678\"}}"
                }) {
            mvc.perform(
                            post("/api/research/stocks/ask")
                                    .contentType(MediaType.APPLICATION_JSON)
                                    .content(body))
                    .andExpect(status().isOk())
                    .andExpect(jsonPath("$.status").value("OK"));
        }
    }

    /** 无意义提问和负数观察价在触发外部取数前终止。 */
    @Test
    void rejectsInvalidInput() throws Exception {
        for (String body :
                new String[] {
                    "{\"question\":\" \"}", "{\"question\":\"观察价\",\"watch_prices\":{\"ADBE\":-2}}"
                }) {
            mvc.perform(
                            post("/api/research/stocks/ask")
                                    .contentType(MediaType.APPLICATION_JSON)
                                    .content(body))
                    .andExpect(status().isBadRequest());
        }
        verifyNoInteractions(quant);
    }
}
