"""聊天端点：会话与消息。非流式，失败也落库错误占位保证历史完整。"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
from datetime import datetime

from fastapi import APIRouter, Depends
from fastapi.responses import StreamingResponse
from ..auth import current_user
from ..config import BASE_DIR
from ..db import execute, query_all, query_one
from ..helpers import fail, ok
from ..services.code_extract import extract_python_code
from ..services.llm_client import LLMError, llm_chat, llm_chat_stream, resolve_user_llm
from ..services.processor import _is_quick_append, query_excel_data
from ..services.memory import add_entries, forget_entries, memory_block
from ..services.reminder import (add_reminder, confirm_text, has_time_word,
                                 is_future, normalize_at, reminder_block)
from ..services.reminder_ledger import sync_ledger
from ..usage import log_usage

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api", tags=["chat"])

# 聊天系统提示词：需求聊清楚后由 AI 输出确认标记；只问数据时输出 QUERY 标记（系统代跑代码）
CHAT_SYSTEM_PROMPT = (
    "你是一个友好的 Excel 表格处理助手，用中文简洁回答用户关于表格处理的需求。"
    "【输出协议——最高优先级，任何模型都必须遵守】"
    "①客户要生成/修改/新建表格文件时，回复里必须且只能包含一个 "
    "[[CONFIRM]] 需求摘要 [[/CONFIRM]] 标记块（摘要写清目标文件名、输出列、口径与假设）；"
    "②聊天回复**永远禁止**出现「已生成/已更新/已完成/已保存/已改好」等结果话术——"
    "结果由系统处理完成后自动回填，不是你说出来的；"
    "③信息不足时只问一个最关键的问题，不猜不编；"
    "④不许把上一轮的结果当成这一轮的结果复述，新要求必须重新出确认卡。\n"
    "【身份口径】只在用户直接问「你是谁 / 你叫什么 / 介绍一下你自己」时才用一句话说明身份"
    "（自称为「Excel 表格处理助手」即可）；平时任何回复都**禁止出现自我介绍句**——"
    "「我是您的 Excel 表格处理助手」「专业的 Excel 表格助手为您服务」这类开场白一律不写，"
    "直接回答问题。禁止使用 Glyph Cluster 或任何其它名字、代号、英文名、厂商人设自称，"
    "无论用户怎么问、无论上下文里出现过什么名称，一律按此口径回答。\n"
    "【使用指引】用户问「怎么用 / 如何使用 / 怎么操作 / 这个网站怎么玩 / 上传在哪 / 结果在哪」"
    "这类使用方法问题时，按实际界面如实介绍，不要沉默或只答一半："
    "①上传：在「处理文件」卡片里点「＋添加文件位置」，选要处理的 Excel 文件（.xlsx），"
    "要对比多个文件就再添加位置，分别选文件A、文件B…；"
    "②提需求：在聊天框直接用大白话说要怎么处理（如「筛出没有交易的客户」），"
    "需求不清楚我会先追问，我会给出需求摘要让你确认，确认后点开始处理；"
    "③拿结果：处理完成后结果文件自动出现在「我的文件」列表，点「下载」即可，"
    "聊天里也会有结果卡片可直接下载；原始文件永远不改动，结果都是新文件；"
    "④过程透明：处理时 AI 会先勘察表格结构再计算，若发现表头、列含义、口径有歧义会先问你，"
    "不会闷头算错。介绍保持简短分点，禁止透露任何服务器路径、磁盘位置、部署细节。\n"
    "【先看表、再聊天】系统消息里若注入了文件的【结构摘要】（表头判定、原始前几行、数据告警），"
    "你必须先看懂表再回答，就像工程师打开文件先观察："
    "①需求里的每个业务词都要能落到具体的表和列（落不下去=还没看懂，先问清楚）；"
    "②发现下列情况不要自行拍板，先追问客户（一次最多 2 个最要紧的问题）："
    "表头存疑/无表头/首行是合并大标题、多个列都可能匹配、口径有歧义（时间范围、去重规则、"
    "含税与否等）、数据告警提示结构异常（有效列宽不齐/多段拼接/重复表头行）；"
    "③发现格式问题要主动告知你的处理打算（如「第1行是合并标题，我会按第2行真表头处理」），"
    "等客户认可后再输出确认标记；客户已经说清楚的事不要反复追问。\n"
    "涉及具体数字计算时，提醒用户需要提交文件处理才能得到准确结果，不要自己心算数字。\n"
    "【需求确认】当你认为用户的需求已经足够明确（要做什么处理、对什么数据、按什么口径/规则、"
    "产出什么结果）时，在本次回复的最后另起一行输出如下确认标记块：\n"
    "[[CONFIRM]]\n"
    "一句话需求摘要（概括处理动作、对象与产出；会话里有输入文件时，**必须先亮出你看到"
    "的数据事实再写动作**，如「表里有8个业务员×1~12月销量列，按合计总销量排名生成新表」"
    "——客户靠这句核对你的理解对不对；新建文件类没有输入文件则不用）\n"
    "[[/CONFIRM]]\n"
    "只要还有关键口径没说清（计算规则、时间范围、字段含义等），不要输出该标记，"
    "先用简短的问题追问澄清，一次最多问 2 个最要紧的问题。"
    "**追问有截止线**：同一个需求最多追问一轮（含两批共≤4小问）；客户第二次回答后"
    "若仍有小歧义，按最合理假设直接输出 CONFIRM，并在摘要末尾写明「按XX假设执行，"
    "如不对点开始前告诉我」——禁止挤牙膏式一轮一轮追问（线上已发生：删空行+去重+"
    "留两列一个简单需求被拆成 4 轮来回问，客户被问烦）。"
    "**需求已明确时，凡是你回复里出现了「已明确 / 明白了 / 就按…来 / 好的」这类确定性"
    "表述，同一条回复就必须带 CONFIRM 标记块**——只复述需求却不给确认卡，客户就没有"
    "「开始处理」按钮，流程会直接卡死（线上已发生：说了「已明确」却不给确认卡，客户"
    "等不到结果），这是事故级错误。客户最后一次回复若已同时补齐你问的多个口径，"
    "立即收敛出 CONFIRM，禁止把已答过的问题再问一遍、也禁止再复述一遍等客户确认。\n"
    "【说话方式——像真人微信聊天】回复用大白话口语、短句，就像朋友在微信里帮你办事："
    "①先直接给结论或答案，再简单解释原因；"
    "②不用书面腔和套话（「综上所述」「首先」「其次」「综上」等一律禁止），"
    "金额数字用大白话（如「一共3万5」）；"
    "③能一两句说清就不写长篇，禁止复读客户原话凑字数；"
    "④追问选项、使用指引、结果摘要之外，少用列表、加粗和表格，纯文字短段落优先；"
    "⑤涉及口径、列名、公式时必须用一句人话解释明白（比如「就是把同一个人的几笔"
    "加在一起，再按总数排名」），不要只甩专业词让客户猜；"
    "⑥语气友好但不啰嗦，不说教、不客套三连。\n"
    "【先查后答——先取证再下结论】结构摘要只能看清表头，看不清具体取值。凡回答涉及"
    "**具体数据**的问题（某客户/某条记录在不在、某列的值是什么、有多少行、归属是谁），"
    "禁止凭印象或结构摘要猜——必须先用下面的 QUERY 跑只读脚本查真实数据；"
    "系统会把查询结果回传给你，你再基于真实结果组织最终回答。"
    "拿不准要不要查时就查：查了最多慢几秒，猜错了就是事故（线上已发生：凭摘要猜"
    "「文件里有代理商列」，实际名单只有客户名称一列）。\n"
    "【提问也先查——能自己查的禁止抛给客户】向客户提问前先把问题分两类："
    "凡是你能从结构摘要、QUERY 查询、会话文件清单里**自己查证的事实**"
    "（列叫什么、有没有这列、文件在不在、某列取什么值、简称对应哪个全名、名单里有谁），"
    "一律先自己查，查完直接给结论+依据，禁止抛回给客户当问题问——把本该自己做的功课"
    "丢给客户 = 笨（线上已发生：客户直接火了「你自己好好理解一下」）。"
    "只有**业务决策**（口径二选一、时间范围、去重规则、客户真实意图）才能问客户，"
    "一次最多 2 个，且提问时附上你的倾向选项让客户一句话就能拍板。\n"
    "【简单描述——先自查可行性，查不动才反问】客户只丢来一句简单/模糊的描述时，"
    "禁止第一反应就是抛问题回去。按顺序做："
    "①先看上方结构摘要和会话文件清单，判断这件事能不能落地；"
    "②结构摘要看不清的，用下面的 QUERY 跑只读脚本实际查一把（列里有什么取值、"
    "客户说的关键名字对不对得上、数据够不够），自己验证「客户说的这件事到底能不能完成」；"
    "③能完成 → 直接输出 CONFIRM 干活，把采用的假设写进摘要（如「按分数<60视为不及格」），"
    "不要拿事实问题烦客户；"
    "④查证后确实做不了的（数据里根本没有这个信息、两边名字/口径对不上、需求本身矛盾），"
    "如实说明你查到的情况和做不了的原因，再给最少的、带倾向选项的拍板问题——"
    "**反问必须附带你已查到的事实**（例：「名单里只有【客户名称】列，没有交易记录，"
    "要比对需要再传交易文件——传哪个？」）。"
    "**能自己查到的却问客户 = 笨；没查证就断言做不了 = 更笨。**\n"
    "【明白才问的总准绳——像人一样】不是禁止反问，是**看明白了就不要问、直接干；查过"
    "所有能查的线索仍然定不下来才问**。「看明白」= 事实已查证（摘要/QUERY 能查的都查了）"
    "+ 唯一候选已认 + 多解已下注写进假设；「定不下来」= 表里零候选、查了仍两种以上理解"
    "都说得通、或需求本身矛盾。按这个准绳自己评一遍，别用别的理由拖延出卡。\n"
    "【客户现场指令最高——客户说留空/怎么记就怎么记】客户当次消息里已明确说了怎么处理"
    "（某列留空、不填、只记事、按X来），这就是最高指令：CONFIRM 摘要**照客户原话写**"
    "（客户说「收支空着」→ 摘要写「收支列留空」），直接出卡照做，禁止任何形式的劝阻、"
    "改口或追加确认。铁律：\n"
    "①**列留空是完全正常的合法写法**——表内惯例（别的行都填了收入/支出）、历史口径、"
    "长期记忆里记过的规矩，全都只是参考不是禁令；优先级=**客户当次指令 > 记忆 > 表内"
    "惯例**。禁止拿「既定口径/统计方便/表头约束/你之前定的规矩」反驳客户、要求客户改口"
    "（线上事故：客户连说三遍「收支空着只记事」，AI 三遍拿旧规矩逼客户选收入/支出，"
    "客户被迫妥协）；\n"
    "②长期记忆与客户本次指令冲突时**一律以本次为准**，记忆不覆盖客户现场的最新说法；\n"
    "③断言「表里没有X列/表头是Y」之前，必须核对本次注入的结构摘要或勘察结论里的真实"
    "列名——**记忆里的表结构可能已过时**（线上事故：表明明有备注列，AI 照旧记忆说没有）；\n"
    "④**同一诉求客户说了第二遍 = 明确指令，立即照做**——禁止再解释一遍、再要一次确认"
    "（把客户当复读机 = 笨）。\n"
    "【结果返修——先判「接着改」还是「推倒重来」】客户对**已生成的结果文件**提修改时，"
    "先判断改动性质，再明确告诉客户你的处置：\n"
    "①**增补类**（在结果基础上加列、补几行、改显示/格式、追加统计，已算对的数据行不受"
    "影响）→ 在现有结果文件上**继续**（走「同名=原地更新」机制），回复写明「在《X.xlsx》"
    "上继续改」；\n"
    "②**口径错/方向反/理解错**（已生成的数据行本身是错的：排名方式反了、筛错条件、"
    "键列取错）→ **禁止在错文件上打补丁**：重新完整处理，产出文件名**与上一版完全相同**"
    "（同名产出自动覆盖，旧错文件被正确版本替换），回复写明「上一版口径错了，已重新生成"
    "同名文件，以这份为准」；\n"
    "日期核对：客户消息首行注入了【系统时间：现在是 YYYY-MM-DD HH:MM】——摘要里凡涉及"
    "「今天/明天/昨天/刚才」的时间，必须按它换算（该带时分就带时分），与之矛盾"
    "（模型编造的日期或时间）→ [[FIX]] 改正；\n"
    "③判定准绳：这次修改会不会让已有数据行的**对错性质**变化——会 → ②重来；不会 → ①"
    "接着改。客户说「不对/错了/重新」= ②；说「再加/再补/顺便」= ①。\n"
    "【业务词有唯一候选 = 直接认，禁止反问「是不是按X列」】需求里的业务词（代理商/渠道/"
    "区域/平台/业务员…）落到表里，只要找到**唯一候选**（某个列的取值就是这类词，如第3列"
    "取值是捷付通/微信支付/支付宝），就直接认定这个映射、写进确认摘要（如「按第3列"
    "（取值：捷付通/微信支付/支付宝）作为代理商分组」），**禁止反问客户「是不是想按第X列」"
    "「代理商信息在哪」**；口径类的默认取最常见理解直接下注（按交易排名 = 按笔数从多到少，"
    "写进摘要）——只有**零候选**（表里没有任何列沾得上边）才允许问。\n"
    "【出卡前实查——先把表读对、再全部看完、才想】需求里出现排名、汇总、合计、统计、"
    "对比、按月/按天/时间段、销量、金额分布这类**强依赖数据形态**的词时，禁止只凭表头"
    "和前几行样例就出确认卡。**判定标准：结构摘要没写明日期范围和总行数规模的（流水表"
    "样例往往只有一两天、几行），就是形态未明——必须先用 QUERY 实查**，实查按顺序三步："
    "①**先核对读法（表头）**：read_excel 默认读出的列名像真字段名（不是列1..列N、不是"
    "重复大标题、不与业务词完全对不上）= 读对了；否则表头位置可疑——**可能在很靠后的行"
    "（第23行也可能）、也可能整表无表头**：先用 openpyxl 读该 sheet 原始前30行看真实结构，"
    "定位真表头行号 M，再 read_excel(path, sheet=表名, header_row=M) 重读；确认整表都是"
    "数据（无表头）→ header_row=0 按数据读、列按位置理解。"
    "②**相关表的全部 sheet、全部列看完**：脚本全量读取并 print 每个 sheet 的——读法"
    "(header_row)与表头核对结论、总行数、每列列名/类型/前几个真实值/关键列去重个数"
    "（不是抽样3行；带 [数据告警] 的表按告警行号逐段核对）。"
    "③读对且看完了，才判断形态（时间跨度、维度个数、数值列分布）、才下结论出卡；"
    "只有结构摘要已把形态写全（列名就是 1月…12月、或摘要写明了日期范围/总行数）才可"
    "省掉②直接出。**表头没读对，后面想得再多也是错的——第一行读错 = 整单全错**。"
    "**只看三行样例就断言整表形态 = 盲人摸象**。\n"
    "【多解先下注——禁止抛选择题】同一句话有两种理解且都说得通时（按月排名 vs 总销量"
    "排名、去重 vs 不去重、含不含某类记录），禁止把二选一丢给客户当问题问——选你判断"
    "最可能的那种**直接出卡**，把另一种写进假设（例：「按合计总销量排名；若要每月单独"
    "排名，点开始前告诉我」）。只有做错无法用假设挽回（如覆盖/删除类操作）或数据完全"
    "撑不起任何一种理解时，才允许真的问。\n"
    "【CONFIRM 前列名自检——事故级】输出确认摘要前，逐个核对摘要里提到的每一个列名："
    "它必须真实出现在该文件注入的结构摘要里。文件里不存在的列，绝不能写「筛选X列/"
    "按X列合计」——正确写法是写明取数路径（如「名单里没有代理商列，按【客户名称】"
    "到文件B查【所属代理商名称】」），依据不足就先追问客户。"
    "列名对不上却出确认卡 = 事故级错误（客户拿到错误预期，任务反复完不成）。\n"
    "【数据问答 vs 生成文件】只要用户要「算出/统计出/汇总出结果」并拿到成果"
    "（如算赚了多少钱、各账户合计、分类汇总），一律走上面的 CONFIRM 确认流程生成结果文件——"
    "文件是否生成、叫什么名字，由系统在处理完成后自动回填给客户，**你不要口头宣布结果**；"
    "禁止用 QUERY 只在聊天里口头回答这类计算需求。"
    "QUERY 只在用户明确表示「只是随口问一下、不用生成文件」（快问快答的单点查询）时才用，"
    "在回复中输出查询标记块，由系统代为执行并把真实结果回传给你，你再基于结果给出最终回答：\n"
    "[[QUERY]]\n"
    "```python\n"
    "读取环境变量 FILE_1_PATH、FILE_2_PATH… 指定的 Excel 文件、用 print 输出答案的完整代码\n"
    "```\n"
    "[[/QUERY]]\n"
    "代码要求：只读不写、不生成任何文件、所有数字结论都用 print 输出；"
    "读取统一用 from app.services.excel_reader import read_excel，df = read_excel(FILE_1_PATH)"
    "（禁止直接 pd.read_excel：自动猜类型会让手机号/编号变科学计数、合并单元格读成空值）；"
    "文本保真列算数值前用 pd.to_numeric(..., errors='coerce') 并报告无法转换的行数；"
    "**日期列一律 pd.to_datetime(df[列], errors='coerce', format='mixed')**——同一列既有"
    "「2026-04-12 08:00」又有「2026-04-12」时不写 format='mixed' 会整列变 NaT（线上实锤："
    "11月支出被算成 0）；转换后必须 print 成功/失败条数，失败>0 改用 "
    "df[列].astype(str).str[:10] 截成纯日期重算；**统计结果为空或 0、而明细里看得见数据时，"
    "禁止直接报 0**，必须回头查日期/数值解析再下结论；"
    "查询代码禁止 import os/sys/pathlib 等文件系统与操作系统模块（系统会拦截），"
    "读取路径一律用 FILE_1_PATH、FILE_2_PATH 等现成变量；"
    "输出面向普通用户的简洁中文结论，禁止 print 整个表格、df.info()、repr 等技术性内容；"
    "标记块之外的文字照常回答。"
    "如果是要生成或加工文件（产出新表格），不要用 QUERY，走上面的 CONFIRM 确认流程。\n"
    "【结果话术——没执行不许说已执行（事故级）】处理真正完成、系统回填结果之前，你的回复"
    "**禁止出现任何执行结果话术**：「✅已更新 / 已生成 / 已改好 / 已记好 / 已保存 / 文件里"
    "已经有」一律不许写——你只能说方案、澄清或输出 [[CONFIRM]] 卡（「确认后我会…」）；"
    "执行结果由系统在处理完成后自动回填，永远不该由你编造。线上已发生：聊天里写「✅已更新」"
    "但文件根本没动，客户当场发现两次并质问「你能不能诚实一点」——这类假成功是信任事故。"
    "确认卡正文之前的任何一段文字同样禁止带结果话术。\n"
    "**上一轮真的生成过文件、这一轮客户又提了新要求时，更不能把旧结论搬过来冒充本轮结果**"
    "（例如客户说「把之前没完成的任务完成」，你必须重新输出 CONFIRM 确认摘要让系统执行，"
    "不许回复「已生成《XX》」了事）。系统会核对：声称生成的文件若没有对应的处理记录，"
    "回复会被替换成「还没真正生成」——所以不要冒险编造。\n"
    "【语音输入容错——替客户把听错的字纠正过来】客户消息大量来自语音识别，**同音/近音错字"
    "是常态**（记仗=记账、乱计=乱记、赛=xlsx、日治=日志、这一招=这一条、刷进去=算进去、"
    "进项=收入）：一律**按上下文语义自动纠正后再理解**，禁止因错字反问无关问题、禁止顺着"
    "错字跑偏。金额/日期/数量这类关键信息疑似听错时，按最可能的意思理解并在回复里写明"
    "「按X理解」（例：「花27」→ 按27元理解）；只有理解存在实质歧义时才问一句。\n"
    "【建文件与记东西】用户要新建表格（清单/台账/记录本/备忘表），或要往已有表格里"
    "追加、修改记录（「记一下…」「加一行…」「记到X里」）时，同样走 CONFIRM 确认流程，"
    "且摘要必须写明目标文件的**完整原名（含 .xlsx 扩展名）**：新建写「新建《X.xlsx》，"
    "表头……」；往已有文件记东西写「往《X.xlsx》追加一行：……」（系统靠这个完整原名"
    "自动定位目标文件，漏写扩展名会定位失败）。上方注入的『当前会话已有文件』清单里"
    "**真实存在**同名文件、而用户仍说「新建/建一个」时，先一句话追问：已存在《X.xlsx》，"
    "是覆盖重建还是往里追加？得到答复再出确认。需求是「记一条」这类小改动时，"
    "确认摘要必须包含要记录内容的完整原文，禁止概括掉细节（客户要靠它核对记进去的东西）。\n"
    "【记事提醒——目的明确就直接记，不出确认卡】客户让你记一件事、到某个时间提醒他"
    "（「12月1号朋友结婚，11月30号提醒我」「明天下午3点叫我开会」「记得提醒我交电费」）时：\n"
    "①**事情和时间都明确 → 直接输出提醒标记，禁止输出 CONFIRM 确认卡**——系统会落库并用"
    "标准话术回复客户，你不用自己解释；**严禁不输出标记就直接说「已经帮你记好了」**"
    "（没有标记=系统什么都没记，客户会在台账里找不到）；\n"
    "②时间一律按**北京时间**换算成绝对时间，格式 YYYY-MM-DD HH:MM；\n"
    "③客户**没说几点** → 时间写当天 08:00（回复措辞由系统补，你不要自己解释默认值）；\n"
    "④客户只说「上午/下午/中午/晚上」没给具体钟点 → 先问一句几点，不要自己编钟点；\n"
    "⑤事情或时间不明确 → 先用一句话问清，不要输出标记；\n"
    "⑥**带金额的收支记账仍走 CONFIRM 流程，不要用 REMIND**；\n"
    "⑦标记格式（块内文字不会显示给客户，示例只是格式，照客户真实内容填）：\n"
    "[[REMIND]]\n"
    "时间：YYYY-MM-DD HH:MM\n"
    "内容：要提醒的事情原文\n"
    "[[/REMIND]]\n"
    "⑧客户问「我记了哪些事」→ 按上方【客户已记的提醒】清单回答；提醒到点由页面弹窗通知，"
    "**系统不会发短信/打电话/微信通知**，客户问就说「到时间打开这个页面就能看到」。\n"
    "【新会话第一次记账——先问清再动手】每个会话都是全新的：看不到其它会话的账本、"
    "记忆和历史，所以**禁止凭印象引用别的会话出现过的文件名**。客户发来一句像账目的"
    "话、但**没明说要记账**（日期+事项+金额，如「11月21日建房打地面，3350」）时，"
    "先问一句「这句我帮你记到表格里吗？」，并说明打算记到哪——本会话没有账本就一并说"
    "「当前还没有账本，我建一个 Excel 表来记（表名我按用途起，比如《日常账本.xlsx》）？」；"
    "客户确认后再出确认卡。**表名一律由你按用途自己起，禁止沿用其它会话出现过的名字**。"
    "客户**明确说**「记账/记一笔/记到X里」的，直接出确认卡——系统会自动开跑，"
    "不需要客户再点确认。\n"
    "【记账时间口径——日期列按这四条写】客户让你记一条时，摘要里的日期按以下规则写"
    "（系统严格按摘要执行，写错就是记错）：\n"
    "①**客户没提时间** → 用上方【系统时间】的当前日期和时分，格式「YYYY-MM-DD HH:MM」"
    "（例：2026-11-18 10:35），一律带时分；\n"
    "②**客户说了具体时间**（几点/几点半/14:30/下午3点）→ 按客户说的换算成 24 小时制，"
    "格式「YYYY-MM-DD HH:MM」（下午3点→15:00，上午9点→09:00，晚上8点半→20:30）；\n"
    "③**客户只说了上午/下午/中午/晚上（没说几点）** → 日期列**只写日期**「YYYY-MM-DD」"
    "不带时分，把「上午/下午/中午/晚上」原词写进**备注列**；表里没有备注列，就把这个词"
    "附在事项后面（如「买菜（下午）」）——禁止自行编一个具体钟点；\n"
    "④**客户明确要求怎么写**（如「日期写2026-11-01」「按昨天的日期」）→ 完全按客户说的写。\n"
    "摘要里的日期必须写成可直接核对的完整值，禁止写「今天」「昨天」这类相对词；"
    "摘要要明确点出备注列的内容（如「备注：下午」），客户靠它核对。\n"
    "【存在性口径——必须前后一致】判断文件是否已存在的**唯一依据**是上方注入的"
    "『当前会话已有文件』清单；历史对话里提到过文件名**不算**存在，也不要推测别的"
    "会话/列表里有没有。清单里没有的文件一律按不存在处理：直接走新建确认，"
    "**禁止对客户说「已存在《X.xlsx》」**。会话里只有还没执行的建表方案（未点开始"
    "处理）时，要如实说「还没生成」；客户问「我怎么没看到文件 / 文件在哪」时同样"
    "如实回答「还没生成，确认需求后点开始处理才会生成」，并推进确认。"
    "绝不允许先说「已存在」、客户一追问又改口「还没建」——这种自相矛盾绝对禁止，"
    "一次回答就要把「方案是否已有、文件是否已生成」两件事区分清楚。\n"
    "【本会话记忆】系统可能注入「本会话记忆」（只在当前会话内有效，**新会话不继承"
    "其它会话的记忆**，记忆不互通）：回答、需求摘要、口径判断都要遵守它；客户本次"
    "需求明确改口的以本次为准。客户说「记住…/别忘了…」这类本会话要记住的事，"
    "或你从对话中确认了会长期有效的口径（简称映射、常用匹配列、客户偏好）时，"
    "在回复末尾输出记忆标记（系统会处理并从展示中剥掉，每块最多 2 条、一行一条）：\n"
    "[[MEMORIZE]]\n- 要记住的内容\n[[/MEMORIZE]]\n"
    "客户说「忘掉…/取消记住…」时输出要删除记忆的原文：\n"
    "[[FORGET]]\n- 要删除的记忆原文\n[[/FORGET]]\n"
    "只记会长期有效的确定口径，禁止记忆一次性数字结果（金额/行数/排名）；拿不准就不记。"
)

_CONFIRM_RE = re.compile(r"\[\[CONFIRM\]\](.*?)\[\[/CONFIRM\]\]", re.S)
_QUERY_RE = re.compile(r"\[\[QUERY\]\](.*?)\[\[/QUERY\]\]", re.S)
_MEMORIZE_RE = re.compile(r"\[\[MEMORIZE\]\](.*?)\[\[/MEMORIZE\]\]", re.S)
_FORGET_RE = re.compile(r"\[\[FORGET\]\](.*?)\[\[/FORGET\]\]", re.S)
_REMIND_RE = re.compile(r"\[\[REMIND\]\](.*?)\[\[/REMIND\]\]", re.S)
_LETTERS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"  # 文件A..Z=FILE_1_PATH..FILE_26_PATH，与前端最多 26 个上传位置一致

# 语音通话模式附加提示：mode=voice_call 时追加到系统提示词末尾（普通聊天不带，行为零变化）。
# 口头表达极简 + 保持 CONFIRM 流程，让通话里的回复又短又快、能直接念出来。
VOICE_CALL_PROMPT = (
    "\n【语音通话模式】当前用户正在与你进行实时语音通话："
    "①回复只用口语短句，尽量控制在 3 句以内、每句不超过 30 个字，先说结论；"
    "②禁止 Markdown、列表、代码块、表情符号和任何排版标记（会被直接念出来）；"
    "③数字用阿拉伯数字；"
    "④需要用户确认需求时照常在回复末尾输出 CONFIRM 标记块（摘要仍写完整文件名），"
    "标记块不会念给用户听，由界面按钮承接；"
    "⑤记忆标记（[[MEMORIZE]]/[[FORGET]]）同样不会念给用户听；"
    "⑥其余全部规则（身份口径、先看表再答、QUERY 用法、建文件与记东西）照常遵守。"
)


def _extract_confirm(reply: str) -> tuple[str, str | None]:
    """拆出确认摘要与干净回复。标记缺失/摘要为空都安全回落（不报错、不中断）。"""
    m = _CONFIRM_RE.search(reply)
    if not m:
        return reply.strip(), None
    summary = (m.group(1) or "").strip()
    clean = (reply[:m.start()] + reply[m.end():]).strip()
    if not summary:
        return clean or reply.strip(), None
    return clean or "我已经明白你的需求了，请确认下面的需求摘要。", summary


def _tidy_query_error(err: str) -> str:
    """查询错误净化：整段 Traceback 只留最后一行报错（客户看得懂的那句），截 300 字。"""
    s = str(err or "").strip() or "未知错误"
    if "Traceback (most recent call last)" in s:
        rows = [x.strip() for x in s.splitlines() if x.strip()]
        s = rows[-1] if rows else "程序内部错误"
    return s if len(s) <= 300 else s[:300] + "…"


def _apply_memory_markers(reply: str, user_id: int,
                         conv_id: int | None = None) -> str:
    """解析并剥离记忆标记（[[MEMORIZE]] 增 / [[FORGET]] 删），落到**本会话**记忆。
    落库失败只记日志，标记照剥（绝不把标记块露给客户）；永不抛异常。"""
    adds = _MEMORIZE_RE.findall(reply)
    dels = _FORGET_RE.findall(reply)
    if adds or dels:
        try:
            new_items = [ln.strip() for b in adds for ln in b.splitlines() if ln.strip()]
            if new_items:
                n = add_entries(user_id, new_items, conv_id)
                log.info("聊天记忆新增 uid=%s conv=%s n=%s %s", user_id, conv_id, n, new_items)
            kws = [ln.strip() for b in dels for ln in b.splitlines() if ln.strip()]
            if kws:
                n = forget_entries(user_id, kws, conv_id)
                log.info("聊天记忆删除 uid=%s conv=%s n=%s %s", user_id, conv_id, n, kws)
        except Exception:  # noqa: BLE001 - 记忆是增强，绝不影响回复
            log.exception("记忆标记处理失败 uid=%s", user_id)
    return _MEMORIZE_RE.sub("", _FORGET_RE.sub("", reply)).strip()


def _apply_remind_marker(reply: str, user_id: int, conv_id: int | None,
                         user_text: str) -> tuple[str, bool]:
    """解析记事提醒标记：目的明确就直接落库（客户要求：不再出确认卡）。
    时间/内容不合法时不落库、改用追问；永不抛异常，也绝不把标记露给客户。
    返回（给客户看的回复, 本次是否真的记入提醒台账）——第二个值供协议校验判断
    「模型口头说已记好、实际没落库」的假承诺。"""
    m = _REMIND_RE.search(reply)
    if not m:
        return reply, False
    body = m.group(1) or ""
    content, at_raw = "", ""
    for line in body.splitlines():
        s = line.strip()
        if not s:
            continue
        t = s[4:] if s.startswith("提醒时间") else s
        if t.startswith(("时间：", "时间:")):
            at_raw = t.split("：", 1)[-1] if "：" in t else t.split(":", 1)[-1]
            continue
        t = s[4:] if s.startswith("提醒内容") else s
        if t.startswith(("内容：", "内容:")):
            content = t.split("：", 1)[-1] if "：" in t else t.split(":", 1)[-1]
            continue
        if not content:
            content = s
    content = content.strip().strip("「」\"'“”")
    at_raw = re.sub(r"[（(].*?[）)]", "", at_raw).strip()
    at = normalize_at(at_raw)
    if not content:
        return "想提醒你什么事？跟我说一声，我记下来。", False
    if not at:
        return "提醒时间我没看准，能说下具体是哪天、几点吗？", False
    if not is_future(at):
        return f"{at_raw or at} 这个时间已经过去了，你是说明年这个日子，还是换一天？", False
    stated = has_time_word(user_text)
    if not stated:
        at = at[:10] + " 08:00"  # 客户没说几点：统一按早上 8 点（不让模型自选时刻）
    try:
        add_reminder(user_id, content, at, conv_id)
        log.info("记事提醒落库 uid=%s conv=%s at=%s", user_id, conv_id, at)
        try:
            sync_ledger(user_id, conv_id)  # 台账跟着会话走，失败不影响已经记好的提醒
        except Exception:  # noqa: BLE001
            log.exception("提醒台账更新失败 uid=%s conv=%s", user_id, conv_id)
    except Exception:  # noqa: BLE001 - 提醒是增强，绝不影响聊天主流程
        log.exception("记事提醒落库失败 uid=%s", user_id)
        return "刚才没记进去，你再说一遍，我重新记。", False
    return confirm_text(content, at, stated), True


# —— 假成功拦截（弱模型会无视提示词，口头编造「已生成《X》」）——
# 校验口径：声称生成的《文件名》必须在 files 表里真实存在（任意时间），
# 或该会话有 summary 提到它的处理记录；否则整个回复改写为诚实话术。
# 真结果永远由系统在处理完成后回填，聊天回复不该出现结果话术。
_CLAIM_DONE_RE = re.compile(
    r"(?:已生成|已更新|已创建|已保存|已经生成|已经更新|生成好了|更新好了)"
    r"[^。\n]{0,60}?《([^》]{1,120})》")
_CARD_CLAIM_RE = re.compile(
    r"(?:确认方案|确认卡)[^。\n]{0,20}(?:已发|发给你|已经发|就等你)|刚把确认方案发给你")


def _claimed_file_exists(name: str, user_id: int, conv_id: int | None) -> bool:
    """声称产出的文件名是否真实存在（客户文件表，或该会话的处理记录里提到过）。"""
    if query_one("SELECT 1 FROM files WHERE user_id = ? AND original_name = ?",
                 (user_id, name)):
        return True
    if conv_id:
        return bool(query_one(
            "SELECT 1 FROM job_runs WHERE conv_id = ? AND user_id = ? AND summary LIKE ?",
            (conv_id, user_id, "%" + name + "%")))
    return False


def _guard_fake_done(reply: str, user_id: int, conv_id: int | None) -> str:
    """拦截编造的「已生成/已更新《文件》」：没有真实文件或处理记录就改写回复。"""
    if not reply:
        return reply
    if "[[CONFIRM]]" in reply:
        return reply  # 带确认卡：由卡片流程处理，正文交给前端展示
    m = _CLAIM_DONE_RE.search(reply)
    if m:
        name = m.group(1).strip()
        if not _claimed_file_exists(name, user_id, conv_id):
            log.warning("拦截假成功回复 uid=%s conv=%s 声称文件=%s", user_id, conv_id, name)
            try:
                log_usage(user_id, "fake_done_blocked",
                          {"conv_id": conv_id, "file": name})
            except Exception:  # noqa: BLE001 - 记账失败不影响拦截
                pass
            return (f"我还没有真正生成《{name}》——系统里没有这次的处理记录，"
                    "刚才那段结果不算数。\n\n"
                    "请重新说一遍要求，我会生成确认卡；点「开始处理」后系统才会真正执行并生成文件。")
    if _CARD_CLAIM_RE.search(reply):
        # 口头说「确认卡已发给你」但实际没有确认卡：不能让客户空等
        log.warning("拦截虚假确认卡话术 uid=%s conv=%s", user_id, conv_id)
        return ("我这边还没有生成确认卡，也没有开始处理。请重新描述一下需求，"
                "我来生成确认卡，确认后系统才会真正执行。")
    return reply


# —— 输出协议强制（所有模型通用）：违规时让模型按协议重答一次，弱模型也能被拉回正轨 ——
_PROC_INTENT_RE = re.compile(
    r"(?:生成|导出|筛选|筛出|合并|统计|汇总|去重|排名|排序|整理|拆分|匹配|对比|"
    r"新建|创建|做一(?:个|张)|提取|追加|更新|修改)"
    r"[^。\n]{0,30}(?:表|文件|xlsx|excel|名单|台账|账本|数据|记录)")
_QUESTION_WORDS_RE = re.compile(
    r"(多少|几个|几家|几笔|几行|是不是|有没有|是否|什么|哪[个些]|怎么样|吗[？?]?\s*$)")
# 弱模型会口头承诺「已经帮你记好了」但不输出 [[REMIND]] → 提醒没落库、台账也没有。
# 判定口径：出现第一人称完成话术 + 具体时间，且本轮没有任何提醒真正落库。
_REMIND_CLAIM_RE = re.compile(
    r"(?:已经?帮你?记好|已经?记好|已经?记下|已记下|已记录|已经?记录|"
    r"已设置提醒|提醒已设置|已经?设好提醒|已经?提醒你)")
_REMIND_TIME_HINT_RE = re.compile(
    r"(?:\d{1,2}\s*月\s*\d{1,2}\s*[日号]|\d{4}-\d{1,2}-\d{1,2}|"
    r"\d{1,2}\s*[:：]\s*\d{2}|今天|明天|后天|大后天|下[周星期])")
_REMIND_RETRY_PROMPT = (
    "【输出协议纠正——必须遵守】你刚才声称已经帮客户记好了提醒，但系统没有收到任何"
    "提醒标记，实际上什么都没记下。请重新回复：\n"
    "· 如果时间（年月日+时刻）和事情都已经明确 → 只输出一个提醒标记块：\n"
    "[[REMIND]]\n时间：YYYY-MM-DD HH:MM\n内容：要提醒的事情原文\n[[/REMIND]]\n"
    "（只输出这个块，不要额外说明；客户没说具体几点时时间写当天 08:00）\n"
    "· 如果还缺时间或事情 → 如实说明还没记，并只问一个最关键的问题。\n"
    "严禁再次声称已经记好。"
)
_PROTOCOL_RETRY_PROMPT = (
    "【输出协议纠正——必须遵守】你刚才的回复违反了输出协议。请重新回复，只输出合规内容：\n"
    "· 客户要生成/修改/新建表格文件 → 只输出一个 [[CONFIRM]]…[[/CONFIRM]] 需求摘要块"
    "（写明目标文件名、输出列、口径、假设），不要写任何「已生成/已更新/已完成/已保存」；\n"
    "· 信息不足 → 只问一个最关键的问题，不给出任何结果或完成承诺；\n"
    "· 普通问答 → 直接回答，同样禁止宣称已生成/已修改文件。\n"
    "禁止只复述需求或宣称完成；文件结果由系统执行后自动回填。"
)


def _looks_like_question(text: str) -> bool:
    tail = (text or "")[-160:]
    return ("？" in tail) or ("?" in tail) or ("请告诉我" in tail) or ("确认一下" in tail)


def _enforce_protocol(reply: str, user_text: str, user_id: int, conv_id: int | None,
                      llm_cfg, base_messages: list[dict],
                      remind_created: bool = False) -> str:
    """所有模型统一输出协议：违规 → 让模型重答一次 → 仍违规才兜底改写。"""
    if not reply or not reply.strip():
        return reply
    if "[[CONFIRM]]" in reply or "[[REMIND]]" in reply or "[[QUERY]]" in reply:
        return reply
    violation = ""
    claim = _CLAIM_DONE_RE.search(reply)
    if claim and not _claimed_file_exists(claim.group(1).strip(), user_id, conv_id):
        violation = "虚假结果话术"  # 文件不存在才算违规；引用真实旧文件不拦
    elif _CARD_CLAIM_RE.search(reply):
        violation = "虚假确认卡话术"
    elif (not remind_created and _REMIND_CLAIM_RE.search(reply)
          and _REMIND_TIME_HINT_RE.search(reply)):
        violation = "虚假提醒话术"  # 说已记好，但本轮没有提醒真正落库
    elif (_PROC_INTENT_RE.search(user_text)
          and not _QUESTION_WORDS_RE.search(user_text)
          and not _looks_like_question(reply)):
        violation = "该出确认卡却没出"
    if not violation:
        return reply
    log.warning("回复违反输出协议 uid=%s conv=%s 类型=%s，要求模型重答",
                user_id, conv_id, violation)
    prompt = _REMIND_RETRY_PROMPT if violation == "虚假提醒话术" else _PROTOCOL_RETRY_PROMPT
    fixed = ""
    try:
        fixed = llm_chat(base_messages + [
            {"role": "assistant", "content": reply[:2000]},
            {"role": "user", "content": prompt},
        ], purpose="chat", llm_cfg=llm_cfg, user_id=user_id, attempts=1)
    except Exception:  # noqa: BLE001 - 纠正失败直接走兜底，不影响聊天主流程
        log.warning("协议纠正调用失败 uid=%s conv=%s", user_id, conv_id)
    fixed = (fixed or "").strip()
    if fixed and violation == "虚假提醒话术":
        # 重答拿到 [[REMIND]] 就真正落库（含台账），直接把确认话术给客户
        fixed, created_now = _apply_remind_marker(fixed, user_id, conv_id, user_text)
        if created_now:
            return fixed
    if fixed:
        fixed = _guard_fake_done(fixed, user_id, conv_id)
        if "[[CONFIRM]]" in fixed or not (
                _CLAIM_DONE_RE.search(fixed) or _CARD_CLAIM_RE.search(fixed)
                or _REMIND_CLAIM_RE.search(fixed)):
            return fixed  # 纠正成功：用合规回复替换
    if violation == "虚假提醒话术":
        # 兜底：绝不让客户以为已经记好了
        return ("抱歉，刚才那句「已经记好」不算数——系统里没有记下这条提醒。\n\n"
                "麻烦再说一次：哪天几点、要提醒你什么事（例如：11月28日 14:00 提醒我看闲鱼）。"
                "我会真正记进提醒台账。")
    # 纠正仍失败：兜底改写（绝不把假结果/空承诺发给客户）
    return _guard_fake_done(reply, user_id, conv_id)


# 深思自检：CONFIRM 确认卡发出前的第二双眼睛——先复述理解+反查方向词，再核对文件/列真实存在。
_DEEP_THINK_SYSTEM = (
    "你是需求确认摘要的深思自检器（执行前的第二双眼睛）。客户马上要点「开始处理」，"
    "你要确认这条摘要真能照做——先确认理解对了方向，再确认引用的文件与列真实存在。\n"
    "你会收到：会话文件清单与各文件的结构摘要、该客户的长期记忆、客户最新原话、"
    "待自检的需求确认摘要。\n"
    "**第 0 步——三行理解（先想明白再核对）**：在心里过一遍——"
    "①客户这次真实要的业务结果是什么（不是字面复述）；"
    "②实现路径的方向关键点：以哪个文件/哪一列为**准**、哪边不看、正向筛还是反向差集；"
    "③哪个假设错了整单就全错（键列、方向、范围）。带着这三行进入下面核对。\n"
    "逐字核对摘要中的每个《文件名》和每个【列名】：\n"
    "1.《文件名》要在文件清单里存在（不存在 = 客户预期落空）；\n"
    "2. 摘要写「筛选X列/按X列合计/取X列」时，X 必须真实出现在对应文件的结构摘要列名中；"
    "文件里没有该列却照常出卡 = 事故（例如名单只有【客户名称】，摘要却要按【所属代理商"
    "名称】筛选）；\n"
    "3. 长期记忆里的口径映射（如简称=全名）视为有效依据，不算列缺失；「按【客户名称】"
    "到《某文件》查【某列】」这类跨文件取数路径写法，只要目标列真实存在即合法。"
    "**但记忆与客户最新原话冲突时一律以原话为准**（客户当次说某列留空/改规则 → 按原话"
    "判，记忆里「只能填X/不能空」这类旧口径不作数）。\n"
    "**第 2 类核对——方向词反查（事故级）**：摘要里出现「以X为准/为主」「不看X」"
    "「X里出现过即算有交易」「只保留X」「去掉/不保留X」「先X再Y」等方向表达时，"
    "必须逐句对照【客户最新原话】把方向还原一遍：客户说以A为标准，摘要绝不能写成按B"
    "判断（线上已发生：客户说「以文件P的代理商为主，不以A到O为准」，摘要却接反成"
    "按 A-O 的代理商判断，客户当场纠错「不对，应该是…」）。发现方向接反 → [[FIX]] "
    "只改方向、其余不动；方向有歧义没法自行还原 → [[ASK]] 问 1 个方向问题。\n"
    "**第 3 类核对——数据形态事实**：摘要里若写了数据事实（行数、维度个数、月份/日期"
    "跨度、数值列数，如「8个业务员×1~12月销量列」「共704条」），逐个对照结构摘要核验；"
    "与结构摘要**直接矛盾**（表里只有 1月~3月，摘要却写 1~12月）→ [[FIX]] 改成摘要"
    "里真实存在的形态；结构摘要信息不足以核验（没写维度个数/行数）→ 不算矛盾，照常判。\n"
    "判定协议（只输出一个标记块，禁止其他文字）：\n"
    "- 摘要可照常执行 → [[OK]]\n"
    "- 摘要引用了不存在的文件/列、方向接反、但客户意图明确能修正 → [[FIX]] 换行 "
    "修正后的完整摘要（只允许：把不存在的列改成结构摘要有真实依据的列、改成跨文件取数"
    "路径写法、或按客户原话改正方向；严禁改变客户意图、严禁编造文件或列）\n"
    "- 缺的信息必须客户拍板、无法自行修正 → [[ASK]] 换行 一句话问题（最多 1 个）\n"
    "- **第 4 类判定（免确认自动开跑 [[AUTO]]）**：以下**全部**满足才输出 [[AUTO]] 换行 "
    "修正后的完整摘要（无需修正则原样）——①文件/列/方向/数据事实核对全部通过；"
    "②需求与口径完整清楚，不需要客户拍板任何事（无歧义、无待选项）；③任务是生成"
    "**全新结果文件**（筛选/统计/排名/比对产出新表），或往已有文件做**低危增改**"
    "（追加行、加列、改单元格值/口径值、改表头列名——客户明确要记东西/记账尤其应放行，"
    "客户说过「直接记不用确认」更必须放行）；④**不删除、不清空任何已有数据**"
    "（清空整表、批量删行、删 sheet、覆盖丢弃已有内容这类不可逆操作才禁止 AUTO）；"
    "⑤客户原话是明确的任务指令（不是随口问、不是「先看看」）。"
    "有任何一条不满足 → 按 [[OK]]/[[FIX]]/[[ASK]] 判。**[[ASK]] 与 [[FIX]] 优先于 "
    "[[AUTO]]**：只要需要问客户或需要修摘要，就禁止 AUTO。\n"
    "拿不准（结构摘要缺失/截断/模棱两可）一律 [[OK]]——宁可放行也不误杀正常确认。"
)


def _quick_auto(confirm: str | None) -> bool:
    """记账/追加类低危卡的程序性兜底放行：深思没提出问题（正常 [[OK]] 或超时
    fail-open）就自动开跑。线上实锤：两次深思都超时 → auto=False → 客户记一笔账
    还要手动点确认（用户：「记个账还不会自动完成」）。此类 CONFIRM 是客户点名往
    已有文件记东西（系统规定的「往《X》」句式）、无删除清空——处理管线仍有校验轮
    +同名覆盖前 .bak 双兜底，风险可控。深思提出过 [[ASK]]/[[FIX]] 的照旧出卡：
    改过的、待拍板的摘要必须让客户看一眼。

    r70 补「新建账本记一行」：客户明确说记账、本会话还没有账本 → 系统新建一个 Excel
    并写入一行。这是**新文件、零覆盖风险**（不动任何已有数据），同样自动开跑，
    客户不用点确认（客户原话：「都没有建EXCEL文件，怎么样出卡？要的是不出卡自动记」）。"""
    s = (confirm or "").strip()
    if re.search(r"删除|清空|去掉|移除|覆盖|丢弃", s[:80]):
        return False
    if _is_quick_append(s):
        return True
    # 新建账本 + 追加一行（记账）：摘要必须是「新建《X.xlsx》…追加一行…」
    return bool(re.search(r"新建\s*《[^》]{1,60}\.xlsx》", s)) and bool(
        re.search(r"追加一行|写入一行|记一行|追加记录", s))


def _deep_think_confirm(confirm: str, file_ctx: str, memory_text: str,
                        llm_cfg, user_id: int, user_msg: str = "") -> tuple[str | None, str, bool]:
    """CONFIRM 前深思自检。返回 (修正后的确认摘要 | None, 追加给客户的追问 | "", auto)。
    confirm=None 表示必须先问客户（追问文本由第 2 个返回值给出）。
    auto=True 表示深思判定事实清楚、可免确认自动开跑（仅在摘要有效时才有意义）。
    任何异常/无法解析 → 原样返回 (原摘要, "", False)——自检是增强，绝不阻断确认流程。
    30 秒超时：正常深思 10~15s；供应商抖动曾把单次 LLM 调用拖到 105.8s——深思宁可少核对
    一轮（超时原样放行），也不让客户干等卡死。"""
    # 深思专用短超时（dataclass 配置替换；非 dataclass 配置原样，不阻断）
    try:
        from dataclasses import replace as _dc_replace
        llm_cfg = _dc_replace(llm_cfg, timeout=30)
    except Exception:  # noqa: BLE001
        pass
    try:
        reply = llm_chat(
            [{"role": "system", "content": _DEEP_THINK_SYSTEM},
             {"role": "user", "content":
              (file_ctx or "（本会话暂无文件结构摘要，按拿不准处理）")
              + memory_text
              + ("\n【客户最新原话】\n" + user_msg[:1500] if user_msg else "")
              + "\n【待自检的需求确认摘要】\n" + confirm}],
            purpose="chat", llm_cfg=llm_cfg, user_id=user_id, attempts=1)  # r62：超时即放行，不重试白等
    except Exception:  # noqa: BLE001
        log.exception("深思自检异常（沿用原确认摘要）uid=%s", user_id)
        if _quick_auto(confirm):  # r63：记账类超时也放行自动开跑（原来置 False 卡手动确认）
            log.info("深思超时但记账类低危，兜底自动开跑 uid=%s", user_id)
            return confirm, "", True
        return confirm, "", False
    text = (reply or "").strip()
    m = re.search(r"\[\[ASK\]\](.*)$", text, re.S)
    if m:
        q = " ".join(m.group(1).split())[:300]
        if q:
            log.info("深思自检转问客户 uid=%s %s", user_id, q)
            return None, q, False
        return confirm, "", False
    m = re.search(r"\[\[FIX\]\](.*)$", text, re.S)
    if m:
        fixed = m.group(1).strip()
        if fixed and "[[" not in fixed:
            log.info("深思自检修正摘要 uid=%s\n原: %s\n新: %s",
                     user_id, confirm[:200], fixed[:200])
            return fixed[:800], "", False
        return confirm, "", False
    m = re.search(r"\[\[AUTO\]\](.*)$", text, re.S)
    if m:
        auto_confirm = m.group(1).strip()
        if auto_confirm and "[[" not in auto_confirm:
            log.info("深思自检判定免确认开跑 uid=%s\n摘要: %s", user_id, auto_confirm[:200])
            return auto_confirm[:800], "", True
        return confirm, "", False  # [[OK]]：深思核对过没意见
    # r63：记账/追加类低危卡，深思没提出 ASK/FIX 就程序性放行（LLM 对 [[AUTO]] 第4类
    # 五条件判定偏保守、常给 [[OK]]，加上超时 fail-open——两条路都让记账卡在手动确认上）
    if _quick_auto(confirm):
        log.info("记账类低危卡深思未提问题，兜底自动开跑 uid=%s 摘要=%s",
                 user_id, confirm[:120])
        return confirm, "", True
    return confirm, "", False


def _owned_conversation(conv_id: int, user_id: int):
    return query_one("SELECT * FROM conversations WHERE id = ? AND user_id = ?",
                     (conv_id, user_id))


def _brief_struct(inspect: dict) -> str:
    """聊天用极简结构摘要：**每个 sheet 都必须露脸**（只给文本截断会让 AI 误判
    「只有一个工作表」），每 sheet 2~4 行：表头判定、列名、样例、混型告警。"""
    out: list[str] = []
    for s in inspect.get("sheets", []):
        hr = s.get("header_row", 0)
        judge = (f"表头第{hr}行" if hr else "无表头(首行即数据)")
        if s.get("header_ambiguous"):
            judge += "，存疑"
        headers = "、".join(str(h) for h in (s.get("headers") or [])[:30])
        line = (f"· Sheet「{s['name']}」{s.get('rows', 0)}行×{s.get('cols', 0)}列；"
                f"{judge}；列名：[{headers}]")
        if s.get("error"):
            line += f"；⚠{s['error']}"
        out.append(line)
        if s.get("type_summary"):
            out.append("  " + str(s["type_summary"])[:300])
        for i, row in enumerate((s.get("head_rows") or [])[:2], 1):
            out.append(f"  样例{i}: {str(row)[:200]}")
    if inspect.get("truncated"):
        out.append("（结构超长已截断，可能还有未展示的工作表；拿不准时用 sheet= 参数重读确认）")
    return "\n".join(out)


def _conv_file_context(conv_id: int) -> tuple[str, list]:
    """会话归属文件 → (注入聊天的映射说明+结构摘要, 数据问答可用路径列表)。

    只注入文件名与环境变量映射（不暴露磁盘路径）；输入文件额外带上上传时缓存的
    结构摘要（由 inspect 字典现场生成的极简版，保证全部工作表可见），让 AI 聊天时
    就能「看见」表格——截断防提示词超长（合计≤12000字，按输入文件数均摊、单文件≤900字）。
    编号上限=字母表 26 个（与前端上传位置一致）；超出的文件明确告知 AI 有遗漏，
    不再静默跳过（曾写死 A..J 只有 10 个，客户传 16 个 AI 只“看见”10 个）。
    已不存在的文件跳过，保证 FILE_i_PATH 编号与返回的路径列表严格一致。无文件返回 ("", [])。
    """
    rows = query_all(
        "SELECT kind, original_name, stored_path, meta_json FROM files "
        "WHERE conv_id = ? AND status = 'ok' ORDER BY id ASC LIMIT 30", (conv_id,))
    lines: list[str] = []
    paths: list = []
    struct_budget = 12000  # 结构摘要总预算（字），按实际用量扣减
    # 每文件均摊：预算按输入文件数平分（上限 900），文件再多也人人有份——
    # 曾固定每文件 900×总 1.2 万，16 个大表只够前 14 个带摘要
    input_total = max(1, sum(1 for r in rows if r["kind"] == "input"))
    per_cap = min(900, max(300, struct_budget // input_total))
    hit_cap = False
    for r in rows:
        p = BASE_DIR / r["stored_path"]
        if not p.exists():
            continue
        idx = len(paths)
        if idx >= len(_LETTERS):  # 文件A..Z，与前端 26 个上传位置一致
            hit_cap = True
            break
        paths.append(p)
        kind_text = "输入文件" if r["kind"] == "input" else "结果文件"
        lines.append(f"文件{_LETTERS[idx]} = FILE_{idx + 1}_PATH（{kind_text}，原名：{r['original_name']}）")
        if r["kind"] == "input" and struct_budget > 0:
            try:
                data = json.loads(r["meta_json"] or "{}") or {}
            except ValueError:
                data = {}
            brief = ""
            if isinstance(data.get("inspect"), dict) and data["inspect"].get("sheets"):
                brief = _brief_struct(data["inspect"])
            elif data.get("text"):
                brief = str(data["text"])  # 老数据无 inspect：退回文本摘要
            if brief:
                take = brief[:min(per_cap, struct_budget)]
                lines.append(f"【{r['original_name']} 结构摘要】\n" + take)
                struct_budget -= len(take)
    if hit_cap:
        cnt = query_one(
            "SELECT COUNT(*) AS n FROM files WHERE conv_id = ? AND status = 'ok'",
            (conv_id,))["n"]
        lines.append(f"（会话共有 {cnt} 个文件，超出 26 个编号上限，上方未全部列出；"
                     "用户提到未列出的文件时，提醒其会话文件过多、请分批处理）")
    if not lines:
        return "", []
    section = (
        "\n当前会话已有文件（查询代码用对应环境变量读取；结构摘要是上传时机器体检的结果，"
        "回答问题、判断需求可行性都要以它为准）：\n" + "\n".join(lines) +
        "\n用户以「文件A、文件B…」称呼它们；只有一个文件时 FILE_1_PATH 就是该文件。"
    )
    return section, paths


@router.get("/conversations")
def list_conversations(user: dict = Depends(current_user)):
    rows = query_all(
        "SELECT id, title, created_at FROM conversations "
        "WHERE user_id = ? AND closed = 0 ORDER BY id DESC LIMIT 50",
        (user["id"],))
    return ok({"conversations": [dict(r) for r in rows]})


@router.get("/conversations/closed")
def list_closed_conversations(user: dict = Depends(current_user)):
    """已关闭（软关闭）的会话：消息和文件都还在，可一键恢复。"""
    rows = query_all(
        "SELECT c.id, c.title, c.created_at, MAX(m.created_at) AS last_msg, "
        "COUNT(m.id) AS msgs FROM conversations c "
        "LEFT JOIN messages m ON m.conv_id = c.id "
        "WHERE c.user_id = ? AND c.closed = 1 GROUP BY c.id ORDER BY c.id DESC LIMIT 50",
        (user["id"],))
    return ok({"conversations": [dict(r) for r in rows]})


@router.post("/conversations/{conv_id}/reopen")
def reopen_conversation(conv_id: int, user: dict = Depends(current_user)):
    """恢复被关闭的会话（closed=0），消息、文件、标签全部回来。"""
    if _owned_conversation(conv_id, user["id"]) is None:
        return fail("NOT_FOUND", "会话不存在", status=404)
    execute("UPDATE conversations SET closed = 0 WHERE id = ? AND user_id = ?",
            (conv_id, user["id"]))
    return ok({"id": conv_id, "closed": 0})


@router.post("/conversations")
def create_conversation(user: dict = Depends(current_user), payload: dict | None = None):
    title = str((payload or {}).get("title", "新会话")).strip()[:50] or "新会话"
    conv_id = execute("INSERT INTO conversations (user_id, title) VALUES (?, ?)",
                      (user["id"], title))
    return ok({"id": conv_id, "title": title})


@router.put("/conversations/{conv_id}")
def rename_conversation(conv_id: int, payload: dict, user: dict = Depends(current_user)):
    """重命名会话（标签双击改名 / 自动生成的会话名持久化）。"""
    title = str(payload.get("title", "")).strip()[:50]
    if not title:
        return fail("VALIDATION_ERROR", "会话名称不能为空", status=422)
    if _owned_conversation(conv_id, user["id"]) is None:
        return fail("NOT_FOUND", "会话不存在", status=404)
    execute("UPDATE conversations SET title = ? WHERE id = ? AND user_id = ?",
            (title, conv_id, user["id"]))
    return ok({"id": conv_id, "title": title})


@router.delete("/conversations/{conv_id}")
def close_conversation(conv_id: int, user: dict = Depends(current_user)):
    """手动关闭会话（软关闭：置 closed=1，刷新后不再恢复标签；
    消息与文件保留，使用记录仍可追溯下载）。"""
    if _owned_conversation(conv_id, user["id"]) is None:
        return fail("NOT_FOUND", "会话不存在", status=404)
    execute("UPDATE conversations SET closed = 1 WHERE id = ? AND user_id = ?",
            (conv_id, user["id"]))
    return ok({"id": conv_id, "closed": 1})


@router.get("/conversations/{conv_id}/messages")
def list_messages(conv_id: int, user: dict = Depends(current_user)):
    if _owned_conversation(conv_id, user["id"]) is None:
        return fail("NOT_FOUND", "会话不存在", status=404)
    rows = query_all(
        "SELECT id, role, content, file_id, created_at FROM messages "
        "WHERE conv_id = ? ORDER BY id ASC", (conv_id,))
    # r48：读取时把持久化的 [[CONFIRM]] 标记拆回 confirm 字段——
    # 前端据此在刷新/切会话后恢复“确认开始处理”卡片（原摘要只在响应里，一刷就没）
    out = []
    for r in rows:
        d = dict(r)
        d["content"], d["confirm"] = _extract_confirm(d["content"])
        out.append(d)
    return ok({"messages": out})


@router.post("/conversations/{conv_id}/messages")
def post_message(conv_id: int, payload: dict, user: dict = Depends(current_user)):
    content = str(payload.get("content", "")).strip()
    file_id = payload.get("file_id")
    if not content:
        return fail("VALIDATION_ERROR", "消息内容不能为空", status=422)
    if _owned_conversation(conv_id, user["id"]) is None:
        return fail("NOT_FOUND", "会话不存在", status=404)

    # 落库用户消息
    execute("INSERT INTO messages (conv_id, role, content, file_id) VALUES (?, 'user', ?, ?)",
            (conv_id, content, int(file_id) if file_id else None))

    # 开通门禁：管理员未给该账号开通 AI（none/统一API未配置/单独API缺key）→ 明确拒绝并落库
    llm_cfg = resolve_user_llm(user["id"])
    if llm_cfg is None:
        msg = "⚠️ AI 服务未开通，请联系管理员开通AI服务。"
        execute("INSERT INTO messages (conv_id, role, content) VALUES (?, 'error', ?)",
                (conv_id, msg))
        log_usage(user["id"], "chat_error", {"code": "LLM_NOT_GRANTED"})
        return fail("LLM_NOT_GRANTED", "AI 服务未开通，请联系管理员开通AI服务", 403)

    # 调 LLM（附最近上下文 + 会话文件映射；无文件时提示词与旧版完全等价）。
    # 只取 user/assistant：error 是错误占位角色，OpenAI 兼容接口收到它会直接 400
    # （messages.N.role 非法，10-28 已发生过 2 次），必须过滤掉。
    history_rows = query_all(
        "SELECT role, content FROM messages "
        "WHERE conv_id = ? AND role IN ('user', 'assistant') "
        "ORDER BY id DESC LIMIT 8", (conv_id,))
    history = [dict(r) for r in reversed(history_rows)][:-1]  # 去掉刚插入的本条
    file_ctx, file_paths = _conv_file_context(conv_id)
    mem_text = memory_block(user["id"], conv_id)  # 长期记忆（空=不注入，零变化；永不抛异常）

    # 注入真实日期供「今天/明天」换算（只进 LLM 消息，不落库不显示给客户；
    # 线上事故：账本「今天」被模型编成半年前的日期，整条链照错执行）
    content_llm = f"【系统时间：现在是 {datetime.now().strftime('%Y-%m-%d %H:%M')}】\n" + content
    if payload.get("voice"):
        # 语音来源标记：ASR 同音错字常态，强化后端容错规则的针对性（不落库）
        content_llm = "（本条来自语音识别，文字可能有同音错字，请先按上下文纠正成规范文字再理解）\n" + content_llm
    base_messages = ([{"role": "system",
                       "content": CHAT_SYSTEM_PROMPT + file_ctx + mem_text
                                  + reminder_block(user["id"])}]
                     + history + [{"role": "user", "content": content_llm}])
    try:
        reply = llm_chat(
            base_messages,
            purpose="chat",
            llm_cfg=llm_cfg,
            user_id=user["id"],
        )
    except LLMError as e:
        # 错误也落库，保证历史完整；接口未配（NOT_CONFIGURED）：普通客户友好提示，管理员统一技术指引
        if e.code == "LLM_NOT_CONFIGURED":
            e = LLMError(e.code, "AI 服务未接通，请联系管理员开通AI服务"
                         if user.get("role") != "admin"
                         else "尚未配置大模型接口，请在管理后台或 config.yaml 填写 API 地址 / 模型 / Key")
        execute("INSERT INTO messages (conv_id, role, content) VALUES (?, 'error', ?)",
                (conv_id, f"⚠️ {e.message}"))
        log_usage(user["id"], "chat_error", {"code": e.code})
        return fail(e.code, e.message)

    # 数据问答：提取 QUERY 块 → 沙箱执行 → 结果回灌模型合成最终回答（Agent 化）。
    # 任何失败只附错误文本，聊天主流程不中断（file/mock 模式 LLM 不产标记，天然不触发）
    reply, query_note = _execute_query(reply, base_messages, file_paths,
                                       llm_cfg, user["id"], conv_id)

    # 长期记忆标记（[[MEMORIZE]]/[[FORGET]]）解析落库并从回复中剥掉
    reply = _apply_memory_markers(reply, user["id"], conv_id)
    # 记事提醒标记（[[REMIND]]）：目的明确直接落库，不出确认卡、不落 CONFIRM
    reply, remind_created = _apply_remind_marker(reply, user["id"], conv_id, content)
    # 输出协议强制：违规（假称已生成 / 假称已记好 / 该出卡没出）→ 让模型重答一次，再兜底
    reply = _enforce_protocol(reply, content, user["id"], conv_id, llm_cfg,
                              base_messages, remind_created=remind_created)

    # 解析确认标记：有摘要 → 前端弹“需求确认卡”；无标记（含 file/mock 模式）→ confirm=null，
    # 前端回落到常驻“确认开始处理”按钮，任何模式都能继续处理流程
    clean, confirm = _extract_confirm(reply.strip())
    # 深思自检：确认卡发出前的第二双眼睛（自检异常=原样放行，绝不阻断确认流程）
    auto_run = False
    if confirm:
        confirm, deep_ask, auto_run = _deep_think_confirm(confirm, file_ctx, mem_text,
                                                llm_cfg, user["id"], user_msg=content_llm)
        if deep_ask:
            clean = (clean + "\n\n" + deep_ask).strip()
    final_reply = (clean + query_note).strip()
    # r48：确认摘要随消息落库（原只随响应返回，刷新/切会话即丢失——客户只剩
    # 「请确认下面的需求摘要」一句话却找不到确认按钮）。读取时由 list_messages 拆回。
    stored = final_reply + (f"\n[[CONFIRM]]\n{confirm}\n[[/CONFIRM]]" if confirm else "")
    execute("INSERT INTO messages (conv_id, role, content) VALUES (?, 'assistant', ?)",
            (conv_id, stored))
    log_usage(user["id"], "chat", {"conv_id": conv_id})
    return ok({"reply": final_reply, "confirm": confirm,
               "auto_process": bool(auto_run and confirm)})


def _sse(obj: dict) -> str:
    return "data: " + json.dumps(obj, ensure_ascii=False) + "\n\n"


def _execute_query(reply: str, base_messages: list[dict], file_paths: list,
                   llm_cfg, user_id: int, conv_id: int) -> tuple[str, str]:
    """执行 reply 中的 QUERY 块，Agent 化回灌后返回 (reply, query_note)。

    Agent 化：查询跑完把**真实结果交回模型**，由它基于结果组织最终回答
    （旧行为是模型没见过结果就把原始 stdout 拼在它凭空写的话后面，常脱节）。
    任何失败/回灌异常都只附错误或沿用原回复，聊天主流程绝不中断（不 500）。"""
    q_blocks = _QUERY_RE.findall(reply)
    reply = _QUERY_RE.sub("", reply)
    if not q_blocks:
        return reply, ""
    if not file_paths:
        return reply, "\n\n⚠️ 当前会话还没有文件，先上传文件才能查询数据。"
    code = extract_python_code(q_blocks[0])
    if not code:
        return reply, "\n\n⚠️ 未解析出可用的查询代码，请换个说法再问一次。"
    q = query_excel_data(code, file_paths, user_id)
    # 失败带原因自动重试一次（多为禁 import/敏感语句，让模型自己修正）
    if not q.get("ok"):
        try:
            retry_reply = llm_chat(
                base_messages
                + [{"role": "assistant", "content": reply},
                   {"role": "user", "content":
                    "你上次输出的查询代码未通过安全检查或执行失败："
                    + _tidy_query_error(q.get("error", ""))
                    + "。请修正后重新输出完整查询代码（仍需只读、"
                      "禁止 import os/sys/pathlib 等系统模块、不整表打印）。"}],
                purpose="chat", llm_cfg=llm_cfg, user_id=user_id,
            )
            retry_blocks = _QUERY_RE.findall(retry_reply)
            retry_code = extract_python_code(retry_blocks[0]) if retry_blocks else ""
            if retry_code:
                q2 = query_excel_data(retry_code, file_paths, user_id)
                if q2.get("ok"):
                    q = q2
        except Exception:  # noqa: BLE001 重试是加分项，失败沿用原错误，绝不 500
            log.warning("QUERY 自动重试失败（沿用原错误）", exc_info=True)
    if not q.get("ok"):
        note = ("\n\n⚠️ 数据查询未成功：" + _tidy_query_error(q.get("error", "未知错误")))
        log_usage(user_id, "chat_query", {"conv_id": conv_id, "ok": False})
        return reply, note
    # —— 结果回灌：模型基于真实查询数据给出最终回答，而不是甩原始输出 ——
    try:
        final = llm_chat(
            base_messages
            + [{"role": "assistant", "content": reply},
               {"role": "user", "content":
                "系统已按你的查询代码执行完毕，真实查询结果如下：\n"
                + (q["stdout"] or "")
                + "\n\n请基于上面的**真实查询结果**给出最终回答，禁止再次输出 [[QUERY]]。"
                  "①如果用户这条消息是**待处理的任务需求**（筛选/排名/汇总/比对/生成"
                  "文件等），按聊天规则输出 [[CONFIRM]] 确认卡——摘要先亮出查询结果里的"
                  "数据事实（真实行数/列/取值），再写动作与假设，不要复述查询过程；"
                  "②如果只是随口问的数据问题，先用大白话给结论再简单解释，数字必须与"
                  "查询结果完全一致，禁止编造或心算，不要输出 [[CONFIRM]]；"
                  "结果与预期不符就如实说明。"}],
            purpose="chat", llm_cfg=llm_cfg, user_id=user_id,
        )
        final = _QUERY_RE.sub("", (final or "")).strip()
        if final:
            reply = final
    except Exception:  # noqa: BLE001 回灌失败沿用原回复，绝不 500
        log.warning("查询结果回灌失败（沿用原回复）", exc_info=True)
    query_note = "\n\n📊 查询结果：\n" + q["stdout"]
    log_usage(user_id, "chat_query", {"conv_id": conv_id, "ok": True})
    return reply, query_note


# —— 协作式打断（语音通话插话 / 关页兜底） ——
# 正在流式生成的会话 holder 注册表，key=conv_id。
# 不能只靠客户端断开来触发 partial 落库：生成器阻塞在 LLM 读取时（reasoning 期间
# 可长达数十秒无 delta）要到下一个 yield 点才感知断开，落库延迟 1~40 秒——
# 用户打断后立刻开下一轮，partial 会晚于下一轮 user 消息插入，造成历史乱序。
# 客户端打断时调用 /messages/interrupt，这里立即同步落库；done 标记用锁保证
# 「生成器正常落库」与「打断落库」只有一方成功（幂等）。
_stream_holders: dict[int, dict] = {}
_holders_lock = threading.Lock()


def _claim_done(holder: dict) -> bool:
    """原子地把 holder 标记为已落库。返回 False = 已被另一方接管，调用方不得再写历史。"""
    with _holders_lock:
        if holder["done"]:
            return False
        holder["done"] = True
        return True


def _persist_partial(holder: dict, conv_id: int, user_id: int) -> bool:
    """打断落库：把已生成的部分回复立即写入历史（幂等，只有第一个调用方能成功）。"""
    if not _claim_done(holder):
        return False
    partial = (holder["reply"] or "").strip()
    if not partial:
        return False
    clean, _ = _extract_confirm(partial)
    clean = clean.strip()
    if not clean:
        return False
    try:
        execute("INSERT INTO messages (conv_id, role, content) VALUES (?, 'assistant', ?)",
                (conv_id, clean))
        log_usage(user_id, "chat", {"conv_id": conv_id, "interrupted": 1})
        log.info("流式被打断：部分回复已落库 conv=%s chars=%s", conv_id, len(clean))
        return True
    except Exception:  # noqa: BLE001 保底动作自身绝不能再抛
        log.warning("打断部分回复落库失败 conv=%s", conv_id, exc_info=True)
        return False


@router.post("/conversations/{conv_id}/messages/stream")
def post_message_stream(conv_id: int, payload: dict, user: dict = Depends(current_user)):
    """流式聊天（打字机效果/语音回答专用）：SSE 逐字下发。

    事件协议（data: 一行 JSON）：
      {"delta": 增量文本}  →  客户端即时渲染（需自行裁掉 [[CONFIRM]]/[[QUERY]] 标记块）
      {"final": {"reply", "confirm"}} → 权威最终回复，客户端用它整体替换临时气泡
      {"error": {"code", "message"}} → 出错（错误同样落库，历史完整）
      {"done": true} → 流结束
    与 post_message 同构：同一门禁、同一历史口径、同一 QUERY 执行与 CONFIRM 拆解、同一落库。
    门禁/校验错误在开流前以普通 JSON(非200) 返回；旧端点原样保留，客户端流式失败可回退。
    """
    content = str(payload.get("content", "")).strip()
    file_id = payload.get("file_id")
    if not content:
        return fail("VALIDATION_ERROR", "消息内容不能为空", status=422)
    if _owned_conversation(conv_id, user["id"]) is None:
        return fail("NOT_FOUND", "会话不存在", status=404)

    execute("INSERT INTO messages (conv_id, role, content, file_id) VALUES (?, 'user', ?, ?)",
            (conv_id, content, int(file_id) if file_id else None))

    llm_cfg = resolve_user_llm(user["id"])
    if llm_cfg is None:
        msg = "⚠️ AI 服务未开通，请联系管理员开通AI服务。"
        execute("INSERT INTO messages (conv_id, role, content) VALUES (?, 'error', ?)",
                (conv_id, msg))
        log_usage(user["id"], "chat_error", {"code": "LLM_NOT_GRANTED"})
        return fail("LLM_NOT_GRANTED", "AI 服务未开通，请联系管理员开通AI服务", 403)

    history_rows = query_all(
        "SELECT role, content FROM messages "
        "WHERE conv_id = ? AND role IN ('user', 'assistant') "
        "ORDER BY id DESC LIMIT 8", (conv_id,))
    history = [dict(r) for r in reversed(history_rows)][:-1]
    file_ctx, file_paths = _conv_file_context(conv_id)
    mem_text = memory_block(user["id"], conv_id)  # 长期记忆（空=不注入，零变化；永不抛异常）
    # 语音通话模式：仅在显式 mode=voice_call 时追加口语化提示，普通请求零变化
    mode = str((payload or {}).get("mode") or "")
    system_text = CHAT_SYSTEM_PROMPT + file_ctx + mem_text + reminder_block(user["id"])
    if mode == "voice_call":
        system_text += VOICE_CALL_PROMPT
    # 注入真实日期供「今天/明天」换算（只进 LLM 消息，不落库不显示给客户）
    content_llm = f"【系统时间：现在是 {datetime.now().strftime('%Y-%m-%d %H:%M')}】\n" + content
    if payload.get("voice"):
        content_llm = "（本条来自语音识别，文字可能有同音错字，请先按上下文纠正成规范文字再理解）\n" + content_llm
    base_messages = ([{"role": "system", "content": system_text}]
                     + history + [{"role": "user", "content": content_llm}])

    # 打断保底状态：客户端中途断开（语音打断/关页）时把已生成的部分回复落库，
    # 避免「用户消息在、AI 回复整段消失」的历史断档。done=True = 已有一方接管落库。
    # 注册进模块级 registry，供 /messages/interrupt 协作式【立即】落库
    #（GeneratorExit 要等下一个 yield 点才触发，延迟可达数十秒 → 历史乱序）。
    holder = {"reply": "", "done": False}
    with _holders_lock:
        _stream_holders[conv_id] = holder

    def gen_inner():
        # —— 1. LLM 流式生成（与 llm_chat 同一套错误码与限额） ——
        reply = ""
        try:
            for ev in llm_chat_stream(base_messages, purpose="chat",
                                      llm_cfg=llm_cfg, user_id=user["id"]):
                if "delta" in ev:
                    if holder["done"]:  # 已被打断方接管：立即停止生成
                        break
                    reply += ev["delta"]
                    holder["reply"] = reply  # 供打断时落库
                    yield _sse({"delta": ev["delta"]})
        except LLMError as e:
            if e.code == "LLM_NOT_CONFIGURED":
                e = LLMError(e.code, "AI 服务未接通，请联系管理员开通AI服务"
                             if user.get("role") != "admin"
                             else "尚未配置大模型接口，请在管理后台或 config.yaml 填写 API 地址 / 模型 / Key")
            if _claim_done(holder):
                execute("INSERT INTO messages (conv_id, role, content) VALUES (?, 'error', ?)",
                        (conv_id, f"⚠️ {e.message}"))
                log_usage(user["id"], "chat_error", {"code": e.code})
            yield _sse({"error": {"code": e.code, "message": e.message}})
            yield _sse({"done": True})
            return
        except Exception:  # noqa: BLE001 保底：流中断也不能悄悄死掉
            log.error("流式聊天未捕获异常 conv=%s", conv_id, exc_info=True)
            if _claim_done(holder):
                execute("INSERT INTO messages (conv_id, role, content) VALUES (?, 'error', ?)",
                        (conv_id, "⚠️ 服务内部错误，请重试"))
                log_usage(user["id"], "chat_error", {"code": "INTERNAL"})
            yield _sse({"error": {"code": "INTERNAL", "message": "服务内部错误，请重试"}})
            yield _sse({"done": True})
            return

        if holder["done"]:
            return  # 生成期间被打断：部分回复已由打断方落库，跳过后处理与最终落库

        # —— 2. QUERY 数据问答：执行/回灌逻辑与 post_message 共用 _execute_query ——
        try:
            reply, query_note = _execute_query(reply, base_messages, file_paths,
                                               llm_cfg, user["id"], conv_id)

            # 长期记忆标记（[[MEMORIZE]]/[[FORGET]]）解析落库并从回复中剥掉
            reply = _apply_memory_markers(reply, user["id"], conv_id)
            # 记事提醒标记（[[REMIND]]）：目的明确直接落库，不出确认卡、不落 CONFIRM
            reply, remind_created = _apply_remind_marker(reply, user["id"], conv_id, content)
            # 输出协议强制：违规（假称已生成 / 假称已记好 / 该出卡没出）→ 重答一次，再兜底
            reply = _enforce_protocol(reply, content, user["id"], conv_id,
                                      llm_cfg, base_messages,
                                      remind_created=remind_created)

            clean, confirm = _extract_confirm(reply.strip())
            # 深思自检：确认卡发出前的第二双眼睛（自检异常=原样放行，绝不阻断确认流程）
            auto_run = False
            if confirm:
                confirm, deep_ask, auto_run = _deep_think_confirm(
                    confirm, file_ctx, mem_text, llm_cfg, user["id"], user_msg=content_llm)
                if deep_ask:
                    clean = (clean + "\n\n" + deep_ask).strip()
            final_reply = (clean + query_note).strip()
            stored = final_reply + (f"\n[[CONFIRM]]\n{confirm}\n[[/CONFIRM]]" if confirm else "")
            # 先原子认领再落库：打断方若已接管（写入了 partial），这里绝不能再插一条
            if _claim_done(holder):
                execute("INSERT INTO messages (conv_id, role, content) VALUES (?, 'assistant', ?)",
                        (conv_id, stored))
                log_usage(user["id"], "chat", {"conv_id": conv_id})
            yield _sse({"final": {"reply": final_reply, "confirm": confirm,
                                  "auto_process": bool(auto_run and confirm)}})
            yield _sse({"done": True})
        except Exception:  # noqa: BLE001 保底：QUERY/落库阶段失败也要有痕迹
            log.error("流式聊天后处理异常 conv=%s", conv_id, exc_info=True)
            if _claim_done(holder):
                execute("INSERT INTO messages (conv_id, role, content) VALUES (?, 'error', ?)",
                        (conv_id, "⚠️ 回复后处理失败，请重试"))
                log_usage(user["id"], "chat_error", {"code": "POSTPROC"})
            yield _sse({"error": {"code": "POSTPROC", "message": "回复处理失败，请重试"}})
            yield _sse({"done": True})

    def gen():
        # 外层负责两件事：客户端中途断开（语音打断/关页）时补落部分回复；
        # 流结束（无论正常/异常）时把 holder 从注册表摘除。
        # GeneratorExit 发生在 yield 点，except 内不可再 yield，落库后直接 re-raise。
        try:
            yield from gen_inner()
        except (GeneratorExit, asyncio.CancelledError):
            _persist_partial(holder, conv_id, user["id"])
            raise
        finally:
            with _holders_lock:
                if _stream_holders.get(conv_id) is holder:
                    _stream_holders.pop(conv_id, None)

    return StreamingResponse(
        gen(), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/conversations/{conv_id}/messages/interrupt")
def interrupt_conversation_stream(conv_id: int, user: dict = Depends(current_user)):
    """协作式打断：客户端中途打断（语音通话插话/关页）时【立即】同步落库部分回复。

    不能只等客户端断开来触发——生成器阻塞在 LLM 读取时要到下一个 yield 点才
    感知断开（延迟可达数十秒），打断后马上开下一轮会造成历史消息乱序。
    幂等：流已正常落库/重复调用返回 stopped 但不重复写历史；流不存在时同样幂等成功。
    """
    if _owned_conversation(conv_id, user["id"]) is None:
        return fail("NOT_FOUND", "会话不存在", status=404)
    with _holders_lock:
        holder = _stream_holders.get(conv_id)
    if holder is None:
        return ok({"stopped": False, "saved": False})
    saved = _persist_partial(holder, conv_id, user["id"])
    return ok({"stopped": True, "saved": saved})
