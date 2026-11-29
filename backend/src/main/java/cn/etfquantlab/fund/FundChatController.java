package cn.etfquantlab.fund;

import cn.etfquantlab.api.QuantClient;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ObjectNode;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Map;
import java.util.UUID;
import java.util.regex.Matcher;
import java.util.regex.Pattern;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RestController;

/** 场外基金问答只读既有公布净值和冻结预测，从服务端取证后交给研究图组织回答。 */
@RestController
public class FundChatController {
    private static final Map<String, Pattern> NAMES =
            Map.of(
                    "460300", Pattern.compile("沪深\\s*300.{0,8}(?:联接|连接|基金)|(?:华泰柏瑞|300)联接"),
                    "007169", Pattern.compile("国开(?:行|债)|易方达中债|债基"),
                    "008701", Pattern.compile("黄金.{0,6}(?:联接|连接)|华夏黄金(?!ETF)"));
    private static final Pattern CODE = Pattern.compile("(?<![0-9])[0-9]{6}(?![0-9])");
    // 债基名称中的“1–3年”是债券期限范围，不是用户指定的净值预测期限。
    private static final Pattern BOND_TENOR = Pattern.compile("1\\s*[-‐‑–—－至~～]\\s*3\\s*年(?=国开)");
    private static final Pattern PERIOD =
            Pattern.compile(
                    "(?<![0-9])([0-9]+|[一二两三四五六七八九十百]+)\\s*(?:个\\s*)?(?:有效)?(?:净值)?"
                            + "(?:观察期|观察日|观测日|观察|观测|期|天|日|周|月|年)");
    private static final Pattern COLLECTIVE =
            Pattern.compile("(?:这|三|3|几)(?:只|支|个)?(?:场外)?基金|三只|3只|所有基金|全部基金|各基金");
    private static final Pattern REVIEW =
            Pattern.compile("复盘|到期|兑现|准不准|准吗|预测准|预测对|实际(收益|表现|结果|涨跌|怎样|怎么样|呢)|命中");
    private static final Pattern FORECAST = Pattern.compile("预测|预估|概率|模型|看涨|看跌|走势|展望");
    private static final Pattern PREVIOUS_RECORD = Pattern.compile("这条|那条|刚才|上一条|前面那|上面那");
    // 用户在等待当前预测到期时，可明确切换到已经实现的其他历史记录。
    private static final Pattern OTHER_HISTORY =
            Pattern.compile("以前|更早|历史|往期|其他.{0,6}到期|找.{0,6}(?:已到期|到期)|有.{0,4}已到期");
    private static final Pattern NAV = Pattern.compile("净值|每份|单位价格");
    private static final List<Integer> HORIZONS = List.of(5, 20, 60);
    private final FundChatEvidence data;
    private final QuantClient quant;
    private final ObjectMapper json;

    /** 复用基金服务的只读资料，以及平台既有的内部鉴权客户端。 */
    public FundChatController(FundChatEvidence data, QuantClient quant, ObjectMapper json) {
        this.data = data;
        this.quant = quant;
        this.json = json;
    }

    public record Ref(String source, UUID id) {}

    public record Context(String asset, Integer horizon, List<Ref> refs) {}

    public record Question(String question, Context context, String asset) {}

    /** 校验查询范围，按意图读取一次必要证据；客户端只可指定基金和冻结记录的引用。 */
    @PostMapping("/api/research/funds/ask")
    public JsonNode ask(@RequestBody Question request) {
        if (request == null
                || request.question() == null
                || request.question().isBlank()
                || request.question().length() > 1000) {
            throw new IllegalArgumentException("研究问题应为 1 到 1000 个字符");
        }
        Context previous = request.context();
        validate(request.asset(), previous);
        String question = request.question().trim();
        Matcher codes = CODE.matcher(question);
        var named = new LinkedHashSet<String>();
        while (codes.find()) {
            if (!FundResearchService.CODES.contains(codes.group())) {
                return clarify("该代码不在这三只场外基金中。请核对基金名称或六位代码。");
            }
            named.add(codes.group());
        }
        for (String code : FundResearchService.CODES) {
            if (NAMES.get(code).matcher(question).find()) {
                named.add(code);
            }
        }
        String intent = BOND_TENOR.matcher(question).replaceAll("");
        if (question.matches(".*(?:联接|连接|指数|债券)\\s*[CcEeＣｃＥｅ].*")
                || (named.isEmpty()
                        && question.matches("(?i).*(?:场内|沪深300ETF|黄金ETF).*")
                        && !question.matches(".*(?:联接|连接).*"))) {
            return clarify("请核对份额或品种，本入口研究三只场外基金的 A 类份额。");
        }
        if (question.matches(".*(实盘盈亏|我的收益|我的盈亏|持仓成本|持有收益|账户余额|赚了多少|亏了多少|我的持仓收益).*")) {
            return clarify("这里可以查询基金每份净值和预测记录。个人盈亏还取决于实际申购、赎回和份额。");
        }
        if (named.isEmpty()
                && request.asset() == null
                && question.matches(".*(?:我的|我买的|我持有的|我持仓的|持有的|持仓).{0,6}基金.*")) {
            return clarify("请提供要研究的基金名称或代码，本入口按公开的基金资料查询。");
        }
        if (request.asset() != null && !named.isEmpty() && !named.contains(request.asset())) {
            return clarify("问题中的基金与手动选择不同，请切换到自动识别或选择对应基金。");
        }
        boolean group = COLLECTIVE.matcher(question).find();
        // 明确写了另一只基金时，不继承上一轮或默认为三只全选。
        if (named.isEmpty() && !group && !genericFundQuestion(question)) {
            return clarify("这只基金的名称未匹配。请用 460300、007169 或 008701 确认研究对象。");
        }
        List<String> assets = List.copyOf(named);
        if (assets.isEmpty()) {
            String inherited =
                    request.asset() != null
                            ? request.asset()
                            : previous == null ? null : previous.asset();
            assets = group || inherited == null ? FundResearchService.CODES : List.of(inherited);
        }
        String kind =
                REVIEW.matcher(intent).find()
                        ? "review"
                        : FORECAST.matcher(intent).find() ? "forecast" : "nav";
        if (kind.equals("nav")
                && previous != null
                && previous.horizon() != null
                && !NAV.matcher(intent).find()
                && (PERIOD.matcher(intent).find() || PREVIOUS_RECORD.matcher(intent).find())) {
            kind = "forecast";
        }
        if (intent.matches(".*(?:买不买|买多少|卖多少|要不要买|买入建议|卖出建议|加仓|减仓|基金经理|费率|分红).*")) {
            return clarify("这里可以查询这三只基金的公布净值、已保存的预测和对应到期结果。");
        }
        if (kind.equals("nav")
                && !NAV.matcher(intent).find()
                && named.isEmpty()
                && !group
                && request.asset() == null) {
            return clarify("可按名称或代码查询三只基金的公布净值，或问某一只基金的 5、20、60 期预测及到期结果。");
        }
        if (kind.equals("nav")
                && (question.matches(".*(涨幅|跌幅|涨跌|涨最多|回撤|最高收益|排名|当年|去年|昨天|昨日|历史净值).*")
                        || PERIOD.matcher(intent).find())) {
            return clarify("当前净值问答提供每只基金最近一次已记录的公布净值和所属日期。");
        }
        if (!kind.equals("nav") && assets.size() != 1) {
            return clarify("请点明要查预测的基金，例如“黄金联接A的20期预测怎样”。");
        }

        String asset = assets.size() == 1 ? assets.get(0) : null;
        boolean same = previous != null && asset != null && asset.equals(previous.asset());
        int horizon = same && previous.horizon() != null ? previous.horizon() : 20;
        if (!kind.equals("nav")) {
            if (intent.matches(".*(?:下周|明天|下个月|下月|下季度|明年).*")) {
                return clarify("请用有效净值观察次数指定期限，例如 5 期、20 期或 60 期。");
            }
            boolean wantsProbability = intent.matches(".*(?:上涨概率|下跌概率|涨的概率|涨幅概率|上涨几率).*");
            if (intent.matches(".*(?:下跌概率|涨幅概率).*")) {
                return clarify("当前短期模型保存的是 5 期上涨概率。20 期和 60 期保存端点收益预测。");
            }
            if (wantsProbability) {
                horizon = 5;
            }
            Matcher period = PERIOD.matcher(intent);
            if (period.find()) {
                horizon = horizon(period);
                if (horizon == 0 || (wantsProbability && horizon != 5) || period.find()) {
                    return clarify("请指定一个有效净值观察期限。5 期查上涨概率，20 或 60 期查端点收益。");
                }
            }
        }
        ObjectNode evidence;
        if (kind.equals("nav")) {
            evidence = data.nav(assets);
        } else if ((kind.equals("review") || PREVIOUS_RECORD.matcher(question).find())
                && same
                && !OTHER_HISTORY.matcher(intent).find()
                && Integer.valueOf(horizon).equals(previous.horizon())
                && previous.refs() != null
                && !previous.refs().isEmpty()) {
            // 追问固定在上一轮的原始预测。空结果表示引用无法核实，不用另一条更新的预测替代。
            evidence = json.createObjectNode();
            var records = evidence.putArray("records");
            for (Ref ref : previous.refs()) {
                data.forecasts(asset, horizon, ref.source(), ref.id(), true)
                        .path("records")
                        .forEach(records::add);
            }
        } else {
            evidence = data.forecasts(asset, horizon, null, null, kind.equals("review"));
        }
        return quant.post(
                "/research/funds/answer",
                Map.of("kind", kind, "assets", assets, "horizon", horizon, "evidence", evidence));
    }

    /** 通用问法允许省略基金名字；带具体名称的未登记基金应提示核对。 */
    private static boolean genericFundQuestion(String question) {
        if (!question.contains("基金")) {
            return true;
        }
        String rest =
                question.replaceAll(
                                "支付宝|场外|上[一轮次]+|请问|看一下|帮我|我买的|我持有的|我持仓的|我的|这[个只支]?|该|那[个只支]?|查询|请查|看看",
                                "")
                        .strip();
        return rest.startsWith("基金") || !rest.matches(".*[\\p{IsHan}]{2,}基金.*");
    }

    /** 单位为有效净值观察，显式日历期限不能直接替换为净值观察次数。 */
    private static int horizon(Matcher period) {
        if (!period.group().matches(".*(?:期|观察|观测|观察日|观测日)$")) {
            return 0;
        }
        return switch (period.group(1)) {
            case "5", "五" -> 5;
            case "20", "二十" -> 20;
            case "60", "六十" -> 60;
            default -> 0;
        };
    }

    /** 核验输入引用的格式；原始记录是否属于该基金、期限和算法由数据服务核实。 */
    private static void validate(String selected, Context previous) {
        if ((selected != null && !FundResearchService.CODES.contains(selected))
                || (previous != null
                        && previous.asset() != null
                        && !FundResearchService.CODES.contains(previous.asset()))
                || (previous != null
                        && previous.horizon() != null
                        && !HORIZONS.contains(previous.horizon()))) {
            throw new IllegalArgumentException("基金或预测期限不在研究范围内");
        }
        if (previous == null || previous.refs() == null) {
            return;
        }
        var refs = previous.refs();
        if (refs.size() > 2
                || refs.stream()
                        .anyMatch(
                                ref ->
                                        ref == null
                                                || ref.id() == null
                                                || ref.source() == null
                                                || !List.of("fund", "unified")
                                                        .contains(ref.source()))
                || refs.stream().distinct().count() != refs.size()
                || (!refs.isEmpty() && (previous.asset() == null || previous.horizon() == null))) {
            throw new IllegalArgumentException("基金冻结记录引用无效");
        }
    }

    /** 未能识别的范围只返回说明，不读取业务库或发起模型任务。 */
    private JsonNode clarify(String answer) {
        return json.valueToTree(
                Map.of(
                        "status",
                        "LIMITED",
                        "answer",
                        answer,
                        "context",
                        Map.of(),
                        "evidence",
                        Map.of("kind", "clarify")));
    }
}
