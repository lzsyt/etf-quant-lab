package cn.etfquantlab.research;

import cn.etfquantlab.api.QuantClient;
import com.fasterxml.jackson.annotation.JsonProperty;
import com.fasterxml.jackson.databind.JsonNode;
import java.math.BigDecimal;
import java.util.Map;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RestController;

/** 投资研究网页的五股入口。沿用现有登录和 CSRF，调用内部研究服务读取公开证据。 */
@RestController
public class StockResearchController {
    private final QuantClient quant;

    /** 复用有内部令牌的分析客户端。 */
    public StockResearchController(QuantClient quant) {
        this.quant = quant;
    }

    public record Context(String symbol) {}

    public record Question(
            String question,
            Context context,
            @JsonProperty("watch_prices") Map<String, BigDecimal> watchPrices) {}

    /** 观察价以股票原币种传入。前端不能指定取数地址，所选股票由 Python 白名单校验。 */
    @PostMapping("/api/research/stocks/ask")
    public JsonNode ask(@RequestBody Question request) {
        if (request == null
                || request.question() == null
                || request.question().isBlank()
                || request.question().length() > 1000) {
            throw new IllegalArgumentException("研究问题应为1到1000个字符");
        }
        var prices =
                request.watchPrices() == null
                        ? Map.<String, BigDecimal>of()
                        : request.watchPrices();
        if (prices.size() > 5
                || prices.values().stream()
                        .anyMatch(value -> value == null || value.signum() <= 0)) {
            throw new IllegalArgumentException("观察价须为相应股票的正数，最多五只");
        }
        return quant.post(
                "/research/stocks/ask",
                new Question(request.question().strip(), request.context(), prices));
    }
}
