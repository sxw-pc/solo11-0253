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

## 跨代维护额度账（maintenance）

`window_budget` 的 legacy `blackout-charge` 保持原样；跨拨钟的维护入账走独立的 append-only 额度账 `clockcourt/maintenance.py`，二者表与裁定互不影响。

入口：`python -B -m clockcourt maintenance --db maintenance.sqlite --fixture fixtures/maintenance-ledger.json`，随后 `python -B -m clockcourt replay --db maintenance.sqlite`。

业务规则：

1. **候选轨迹与最坏并集**：一段维护携带若干仍合法的物理轨迹（半开整数区间）。可消费余额按所有合法世界上的**最坏占用并集**预留，因此只有在每条仍合法的回拨轨迹上都能兑现的额度才允许承诺或结转。
2. **同物理区间只扣一次**：并集天然去重；同时到场、落在相同物理区间的第二班组记为 `corroborated` 佐证，边际占用为 0，不重复扣。
3. **共享校时偏移组**：同一可疑偏移是一个未知量。同组段落在任一可行世界必须取一致 delta，组域取交集；由单段极值拼出、无法同时成立的最大跨度在入账时即判 `maintenance_trajectory_infeasible`。联合实测 settle 一个段后，同组其他段隐含不同 delta 的轨迹同步修剪。
4. **实结转与更正交易**：联合实测只追加 `correction` 负行释放余量，历史 `provisional` 占用行不改写；手工更正受历史占用上限约束。`measured` 合同把真实余量 `carried` 给下一班；`assured` 合同在备份信任根缺失时把余量留作原账 `reserve` 责任，只有可替代信任根的证据到位才经 `reserve-release` 转出。
5. **跨代不混并**：名义标签相同但物理区间不同的跨代证据按独立段入账，只有时间轴上相同的物理区间才允许合并。
6. **重放无重复**：事件幂等由 events 台账保证，段 id 重复由模块层拦截；空库重放逐表核验确定一致。

范围限定同一节点、最多六段维护、有限整数偏移。
