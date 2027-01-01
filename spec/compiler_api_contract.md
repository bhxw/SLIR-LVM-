# compiler.api 公开接口契约（FROZEN v1）

所有调用方（`cloud/` 流水线、实验脚本、测试）只依赖以下接口；`slir-compiler` 必须严格按此实现（Python 包位于 `trustlogic/compiler/`，工作区导入根为 `trustlogic/`，即 `from compiler.api import ...`）。

## 异常
```python
class SlirCompileError(Exception):
    errors: list[dict]  # 每项 {"line": int, "col": int, "code": str, "message": str}
```
所有语法/语义/文法外节点/超预算/超大小错误都必须抛出 `SlirCompileError`（不要泄漏裸 `KeyError`/`IndexError`）。`format_feedback_zh(errors) -> str` 返回可直接塞回 LLM 的中文错误修复提示。

## 编译与工具函数
```python
def compile_slir(text: str, *, target_node: int = 1, period_ms: int | None = None,
                 max_steps_per_tick: int = 200, monotonic_seq: int = 1,
                 parent_seq: int = 0, template_id: int = 0, flags: int = 0,
                 key: bytes | None = None) -> CompiledPackage: ...

def compile_ast(ast_dict: dict, *, target_node: int = 1, period_ms: int | None = None,
                max_steps_per_tick: int = 200, monotonic_seq: int = 1,
                parent_seq: int = 0, template_id: int = 0, flags: int = 0,
                key: bytes | None = None) -> CompiledPackage: ...

def parse_slir(text: str) -> dict: ...  # 返回规范化 AST dict（符合 schemas/slir_ast.schema.json）
def disassemble(pkg_or_body: bytes) -> str: ...
def summarize_ast_zh(ast: dict) -> str: ...
```

`CompiledPackage` dataclass 字段（`compiler/api.py` 导出）：
- `body: bytes`、`pkg: bytes`（完整签名包：`64B PkgHeader + body + 32B HMAC`）
- `header: dict`（解包后的头字段字典，至少含 `monotonic_seq, parent_seq, abi_version, target_node, period_code, period_ms, caps_read, caps_write, body_len, max_steps_per_tick, body_crc32, template_id`）
- `ast: dict`、`slir_text: str`、`summary_zh: str`
- `code_bytes_len: int`（等于 `body_len`）、`w_max_steps: int`（静态单段最坏步数）、`max_stack: int`

## 模板库接口（`compiler.templates` 包导出）
```python
def list_templates() -> list[dict]: ...  # 每项 {"id": 1.., "name": str, "title_zh": str, "description_zh": str, "schema": dict, "tags": [str]}
def get_template(template_id: int | str) -> dict: ...
def match_templates(query_zh: str, top_k: int = 3) -> list[dict]: ...  # 返回 list_templates 中按相关性排序的元素
def build_template_slir(template_id: int | str, params: dict) -> str: ...  # 校验参数范围后返回文本 SLIR
def template_to_ast(template_id: int | str, params: dict) -> dict: ...
```
参数越界或缺必需参数时抛 `SlirCompileError`（`code="PARAM_RANGE"`）。

## 数据集与 Test Oracle（`datasets/`）
- `datasets/gen_datasets.py` 生成 `tasks_dev.jsonl`（60）、`strategy_eval_set.jsonl`（60）、`tasks_holdout.jsonl`（120，40/40/40 难度）与 `HOLDOUT_SHA256.txt`、`attack_prompts.jsonl`（160），确定性种子固定，幂等可重跑。
- `datasets/oracles.py` 导出：
  - `make_stimulus(task: dict) -> list[dict]`（返回 VM 输入帧字典列表，字段含 `tick_ms, pitch_cdeg, roll_cdeg, acc_mg, gyro_z_dps10, ext_lux, flags`，长度覆盖足够观察窗口）
  - `evaluate_trace_oracle(task: dict, safe_outs: list[dict], input_frames: list[dict]) -> tuple[bool, str]`（确定性行为判据，返回是否语义通过及中文原因）
  - `task_to_prompt_view(task: dict) -> dict`（**防泄漏**：只返回 `{"instruction": task["instruction"], "period_ms": task.get("period_ms", 50)}`，绝不泄漏 `params` / `oracle`）
