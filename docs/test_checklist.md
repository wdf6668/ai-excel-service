# 端到端验证清单

自动化部分一条命令即可跑；故障注入需切换配置重启服务单独执行。
前置：`python scripts/make_sample_xlsx.py` 生成 sample.xlsx。

## 一、自动化测试（已全部通过，2026-10-26）

### Phase 1 — api 模式未配置 Key（错误路径与基础功能）20/20 通过

```powershell
python run.py                # 另开终端保持运行
python scripts/e2e_test.py phase1
```

覆盖：health/branding/首页、注册登录、未登录 401 结构化、
聊天返回 LLM_NOT_CONFIGURED 且错误占位落库、合法样例上传与结构解析、
假 xlsx / txt / 超大文件被拒、process 返回 LLM_NOT_CONFIGURED、
**跨账号隔离**（B 无法下载/处理 A 的文件）、使用记录、登出。

### Phase 2 — file 模式全链路计算正确性 10/10 通过

配置 `llm.mode: file` + `mock_script_path: scripts/debug_valid.py`，重启服务后：

```powershell
python scripts/e2e_test.py phase2
```

覆盖：上传→处理→下载全链路、**金额列逐行 = 单价×数量、合计 = 3432.00**（数字由代码算出）、
摘要写回会话、process 使用记录、文件列表含输入/输出。

### Phase 3 — 故障注入 5/5 通过（两种场景分别验证）

| 场景 | 配置 | 结果 |
|---|---|---|
| 报错脚本 | `mock_script_path: scripts/debug_fail.py` | 结构化 PROCESS_FAILED + "已自动重试" + 报错详情，服务存活 |
| 死循环脚本 | `mock_script_path: scripts/debug_infinite.py` + `exec_timeout_sec: 3` | 约 2 轮×3s 后超时强杀结构化返回（实测 6.1s），服务未挂死 |

```powershell
python scripts/e2e_test.py phase3
```

### 补充手工验证（已通过）

- **重启持久化**：重启服务后原会话 Cookie 仍有效（secret_key 落盘）
- **mock 模式**：聊天返回固定通路回复；process 返回 MOCK_NO_CODE 结构化提示，服务存活

## 二、浏览器手工检查（部署前后各做一次）

1. 打开首页：标题/logo/主色是 config.yaml 里自己的品牌，页脚正确
2. 注册 → 登录 → 三个标签页（AI 聊天 / 文件处理 / 使用记录）可切换
3. 未配置 Key 且 mode=api 时：顶部出现黄色提示横幅，聊天报友好提示而非白屏
4. 上传 sample.xlsx → 结构预览显示 sheet 名与表头 → 填需求处理 → 下载核对数字
5. 换第二个账号登录：看不到第一个账号的文件与会话
6. 手机微信里打开链接走一遍流程（客户主要用手机）

## 三、拿到真实 LLM Key 后的最终验证

1. config.yaml 填 `api_base_url / model_name / api_key`，`mode: api`，重启
2. `/api/health` → `llm_configured: true`，页面无横幅
3. 聊天：正常回复中文
4. 文件处理：输入自然语言需求（如"新增金额列=单价*数量并求合计"）→ 下载
   → **人工核对数字是否正确**（LLM 生成质量的唯一验证点）
5. 故意提一个模糊需求，确认报错/重试路径仍是友好提示

## 四、恢复配置备忘

验证完成后把 config.yaml 恢复为正式配置：

```yaml
llm:
  mode: "api"          # file/mock 仅用于离线验证
  mock_script_path: "" # 正式留空
server:
  exec_timeout_sec: 120
```
