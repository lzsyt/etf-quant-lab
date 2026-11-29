package cn.etfquantlab;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;
import static org.mockito.ArgumentMatchers.*;
import static org.mockito.Mockito.*;

import cn.etfquantlab.api.QuantClient;
import cn.etfquantlab.fund.FundChatController;
import cn.etfquantlab.fund.FundChatController.Context;
import cn.etfquantlab.fund.FundChatController.Question;
import cn.etfquantlab.fund.FundChatController.Ref;
import cn.etfquantlab.fund.FundChatEvidence;
import cn.etfquantlab.fund.FundResearchService;
import com.fasterxml.jackson.databind.ObjectMapper;
import java.util.List;
import java.util.UUID;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;

/** 从网页基金入口检验名称、期限、追问记录和跨对象切换。 */
class FundChatControllerTest {
    private final FundChatEvidence data = mock(FundChatEvidence.class);
    private final QuantClient quant = mock(QuantClient.class);
    private final ObjectMapper json = new ObjectMapper();
    private final FundChatController controller = new FundChatController(data, quant, json);

    /** 内部图回显收到的证据以核对请求内容。 */
    @BeforeEach
    void prepare() {
        when(quant.post(eq("/research/funds/answer"), any()))
                .thenAnswer(c -> json.valueToTree(c.getArgument(1, Object.class)));
        when(data.nav(anyList())).thenReturn(json.createObjectNode());
        when(data.forecasts(anyString(), anyInt(), any(), any(), anyBoolean()))
                .thenReturn(json.createObjectNode());
    }

    /** 三只合问和以债券期限命名的基金均使用基金自己的净值。 */
    @Test
    void navAndBondName() {
        controller.ask(new Question("三只场外基金最新净值是多少？", null, null));
        verify(data).nav(FundResearchService.CODES);
        controller.ask(new Question("易方达中债1–3年国开行债券指数A的净值？", null, null));
        verify(data).nav(List.of("007169"));
        var forecast = controller.ask(new Question("易方达中债1–3年国开行债券指数A的60期预测怎样？", null, null));
        assertThat(forecast.path("kind").asText()).isEqualTo("forecast");
        verify(data).forecasts("007169", 60, null, null, false);
    }

    /** 同基金同期限的追问只查原始冻结主键；新基金、新期限独立找证据。 */
    @Test
    void reviewPinnedAndSwitch() {
        Ref ref = new Ref("fund", UUID.randomUUID());
        Context previous = new Context("008701", 20, List.of(ref));
        controller.ask(new Question("上次的预测到期后实际怎样？", previous, null));
        verify(data).forecasts("008701", 20, "fund", ref.id(), true);
        controller.ask(new Question("那以前有已到期的能复盘吗？", previous, null));
        verify(data).forecasts("008701", 20, null, null, true);
        controller.ask(new Question("那沪深300联接A的到期结果呢？", previous, null));
        verify(data).forecasts("460300", 20, null, null, true);
        controller.ask(new Question("它的5期预测呢？", previous, null));
        verify(data).forecasts("008701", 5, null, null, false);
    }

    /** 省略“预测”的期限追问沿用当前基金，换到“债基”时只读债基本身。 */
    @Test
    void implicitFollowupAndBondAlias() {
        var context = new Context("008701", 20, List.of(new Ref("fund", UUID.randomUUID())));
        controller.ask(new Question("那60期呢？", context, null));
        verify(data).forecasts("008701", 60, null, null, false);
        controller.ask(new Question("债基最新净值是多少？", context, null));
        verify(data).nav(List.of("007169"));
        var other = controller.ask(new Question("易方达消费基金净值是多少？", context, null));
        assertThat(other.path("evidence").path("kind").asText()).isEqualTo("clarify");
    }

    /** 没有指定期数的上涨概率使用5期，其他期限不会转换成概率。 */
    @Test
    void probabilityUsesItsActualForecastTarget() {
        controller.ask(new Question("黄金联接A的上涨概率是多少？", null, null));
        verify(data).forecasts("008701", 5, null, null, false);
        var wrong = controller.ask(new Question("黄金联接A的60期上涨概率是多少？", null, null));
        assertThat(wrong.path("evidence").path("kind").asText()).isEqualTo("clarify");
    }

    /** 错代码、场内产品、份额、日历期限和个人盈亏都不能替换成清单中的净值或预测。 */
    @Test
    void strictScope() {
        for (String question :
                List.of(
                        "510300的最新净值？",
                        "黄金ETF呢？",
                        "黄金联接C的净值？",
                        "黄金联接A未来3个月走势？",
                        "黄金联接A最近20天涨幅？",
                        "我的持仓收益是多少？",
                        "我持有的基金最新净值是多少？")) {
            assertThat(
                            controller
                                    .ask(new Question(question, null, null))
                                    .path("evidence")
                                    .path("kind")
                                    .asText())
                    .isEqualTo("clarify");
        }
        verifyNoInteractions(data, quant);
    }

    /** 客户端不可附带任意数据表来源或未经支持的预测期限。 */
    @Test
    void rejectInvalidRefs() {
        var context = new Context("008701", 20, List.of(new Ref("gold", UUID.randomUUID())));
        assertThatThrownBy(() -> controller.ask(new Question("到期了吗？", context, null)))
                .isInstanceOf(IllegalArgumentException.class);
        verifyNoInteractions(data, quant);
    }
}
