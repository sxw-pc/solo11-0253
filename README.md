# 节点时钟证据与租约栅栏庭

本项目是离线云原生业务控制面模拟。使用 Python 标准库和 SQLite；数据、身份与时间均为合成 fixture，不操作真实集群。

## 三个业务子系统

### 时间源合议庭

剔除过期与失信来源后给出节点可信时间区间。持久化：sources,samples,consensus_windows 分别保存身份、代际、状态与相互引用的决定凭据。

入口：`python -m clockcourt source --db state.sqlite --fixture fixtures/source_normal.json`。

### 节点时钟庭

节点时间区间超出业务容差时围栏其现役时钟代际。持久化：nodes,clock_epochs,drift_cases 分别保存身份、代际、状态与相互引用的决定凭据。

入口：`python -m clockcourt clock --db state.sqlite --fixture fixtures/clock_normal.json`。

### 租约执行庭

任务只凭当前可信节点代际及窗口内租约执行。持久化：lease_grants,task_receipts,expiry_cases 分别保存身份、代际、状态与相互引用的决定凭据。

入口：`python -m clockcourt lease --db state.sqlite --fixture fixtures/lease_normal.json`。

## 首版业务能力

1. **时间源登记**：时间源登记 的独立裁定：来源身份和权重域必须可追溯才参加合议。失败边界：时间源登记 的异常输入或迟到事实：相同名称的新证书不继承可信状态
2. **观测样本入账**：观测样本入账 的独立裁定：样本绑定来源代际与观测序号并去重。失败边界：观测样本入账 的异常输入或迟到事实：乱序旧样本不覆盖最新边界
3. **可信区间合议**：可信区间合议 的独立裁定：至少两个独立来源的区间交集形成节点时间证据。失败边界：可信区间合议 的异常输入或迟到事实：来源意见不相交时输出不可判定
4. **节点漂移裁定**：节点漂移裁定 的独立裁定：可信区间与节点读数差值决定运行或隔离。失败边界：节点漂移裁定 的异常输入或迟到事实：回跳越界即冻结节点租约
5. **时钟代际恢复**：时钟代际恢复 的独立裁定：恢复需新来源窗口与连续单调样本。失败边界：时钟代际恢复 的异常输入或迟到事实：单个补正值不能直接解除围栏
6. **任务租约发放**：任务租约发放 的独立裁定：租期必须落在可信时间区间并绑定节点代际。失败边界：任务租约发放 的异常输入或迟到事实：不可信节点不得新获任务
7. **执行回执验收**：执行回执验收 的独立裁定：回执绑定任务、租约、节点 UID 与时钟代际。失败边界：执行回执验收 的异常输入或迟到事实：旧代际回执不得完成新任务
8. **超时追回**：超时追回 的独立裁定：用可信下界判定任务确实过期再追回。失败边界：超时追回 的异常输入或迟到事实：时间意见分歧时保留待裁而非误回收

## 本地运行与验证

在仓库根目录运行：

```sh
python -m clockcourt demo --db demo.sqlite
python -m clockcourt replay --db demo.sqlite
python -m unittest discover -s tests -v
```

每个子系统提供一份独立正常 fixture 与一份实质失败 fixture；`fixtures/path.json` 串联跨子系统场景。每条命令保留原始输入、决定与不可变事件，`replay` 在空数据库重建状态并逐表核验。

## 业务边界

- **时间源合议庭 → 节点时钟庭**：节点 node-a 的时间源 s1/s2 将可信区间收窄到 100–103，节点读数 101 可维持代际 2；来源 s2 撤销后合议不足，代际 2 立即进入围栏。失败分支：旧来源 s2 的迟到样本不能恢复合议，多源窗口未重建前 node-a 不得获新租约
- **节点时钟庭 → 租约执行庭**：node-a 代际 2 的漂移在窗口 100–103 内可获任务 job-1 的租约；回跳到 90 后代际 2 围栏，迟到 job-1 完成回执不得算成功。失败分支：只更新节点读数不更新租约栅栏会把旧回执错误结算，须保留租约和节点两侧原证据
- **时间源合议庭 → 租约执行庭**：s1/s2 对 job-1 到期下界达成一致后租约庭可追回任务；若两个来源分歧导致下界不确定则保留待裁并维持任务归属。失败分支：单来源将时间推进到过期点不能误收回仍可能有效的任务租约

该仓仅实现本地业务状态与回执协议；不连接真实 Kubernetes、设备插件、时间服务或告警平台。

## Offline shadow dispatch

A finished shadow lease can qualify its cohort for a one-use dispatch seat. Fencing the run generation prevents future admission. Run `python -B -m clockcourt burnin --db shadow.sqlite --fixture fixtures/shadow-dispatch.json` followed by `python -B -m clockcourt replay --db shadow.sqlite`.

`python -B -m clockcourt timeline --fixture fixtures/trace-and-bench.json --db trace.sqlite` exercises trace translation, exposure measurements and bench consumption, including source revocation.

## 双时钟调相庭（本地双时钟调相控制）

两台给同一服务授时的模拟时钟 A、B 起始真实相位 (0,0)、靶点 (2,2)，任一步落库后仍在线设备的相位差绝对值不得超过 1；全程限两台设备、12 个动作。该子系统只在本地运行（标准库 + SQLite + 合成夹具），不连接真实设备。

核心原则：**变更能否实施看实际执行器的逐步时序，不看最终数值**。

- `clockcourt/phase_actuator.py` 是模拟执行器夹具运行时：`pa_devices` 保存真实落点/供时/链路/操作员代际，`pa_moves` 是每步真实落库的执行器时序（含真实 from/to 与回执命运），`pa_timeline` 是有序物理事件流。每步可声明落库后 `ack_lost`（已落库但回执丢失）、`offline_after`（落库后失联）或 `generation_after`（落库后代际改变并围栏节点）。
- `clockcourt/phasectl.py` 提供合同、证据注释规划器与逐步闸门：每个候选步都按执行器**真实相位**校验在线差上限、靶点不越界、授权步长；规划输出带每步前后相位与最大在线差证据，无解时给出 `no_legal_first_step` 不可行说明，绝不输出无法逐步执行的计划。
- `clockcourt/phase_drill.py` 是闭环编排：每步先取规划首动作，凭确认回执推进；回执未达时先 `phase-readback` 再 `phase-reconcile`，按执行器真实位置把未决动作判为 `physically_executed`/`not_executed`/`indistinguishable`；物理结果当时无法区分即阻塞，不推出未证实安全的下一步。节点代际围栏后拒绝旧操作员会话（`move_denied_stale_operator`/`move_denied_node_generation`），经时钟庭恢复可信代际后用 `phase-handover` 把已真实执行的相位移交新操作员。

两份合同的实际区别直接落表：

- **不停钟合同 `no_stop`**：A/B 全程在线，执行已确认的交替步法（夹具中为 A+1,B+1,A+1,B+1），`phase_stop_intervals` 为空。
- **短暂停钟合同 `short_stop`**：A 有一段非零真实停供区间，区间内允许授权刻度跳步（A+2、B+2 的两步操作），重新供时前 `phase-verify` 确认两台真实落点并由 `phase-supply-resume` 复验在线差，随后恢复双时钟。

运行全部演练盘（含丢失确认双盘、大小 2 不可行盘、失联/换代分步恢复、不可区分阻塞）：

```sh
python -B -m clockcourt phase-drill --fixture fixtures/phase-drills.json --db phase-drill.sqlite
python -B -m clockcourt replay --db phase-drill.sqlite
python -B -m clockcourt phase-report --db phase-drill.sqlite --run-id drill-stop
```

线性可重放事件夹具（与其他 fixture 同为 `{command,input}` 事件流，覆盖不停钟、短暂停钟、换代移交三段）：

```sh
python -B -m clockcourt phasectl --fixture fixtures/phase-alignment.json --db phase-alignment.sqlite
python -B -m clockcourt replay --db phase-alignment.sqlite
python -B -m unittest tests.test_phase_control -v
```

验收可直接读 `pa_moves`/`pa_timeline`（执行器时序）、`clock_epochs` 与 `phase_actions.node_epoch`（节点许可）、`phase_stop_intervals`（两份合同的实际停供区别）、`phase_plans.reason`（不可行说明）、`phase_reconciliations`/`phase_handovers`（分步恢复与移交），并以 `replay` 逐表核验。回归见 `tests/test_phase_control.py`。
