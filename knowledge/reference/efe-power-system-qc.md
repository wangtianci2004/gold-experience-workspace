# EFE 电力系统题目质检口径（《DomainLead以及engineering Team讲解》转写）

原件：余科翰 2026-12-29 在飞书发的《DomainLead以及engineering Team讲解.pdf》（22 页）。余科翰：「以后用这个做 EFE 电力系统题目的质检」。适用于 EFE 电力系统题目（Harbor 格式的任务包）的质检。

## 1. EFE 的分工和原则

- EFE 是涵盖 30–40 个 Domain 的大型 Benchmark，统一 Harbor 格式的 Task。
- Domain Lead 对 Task 的专业正确性负责；Engineering Team 对工程实现、运行验证和质量检查负责。
- 所有 Task 必须由真实领域专家参与人工标注和审核，Brew Factory 只做转换和验证。
- 题目越难越好；专业软件、多模态的题更难。

## 2. Harbor 任务目录结构

```
task/
├── instruction.md            # 任务说明：目标、输入、输出路径与文件名
├── task.toml                 # 元数据、Agent 资源、时限、Verifier 配置
├── environment/
│   ├── Dockerfile            # 沙盒环境：专业软件、依赖、工具
│   └── data/                 # 专家提供的全部输入材料
├── solution/
│   ├── solve.sh              # 参考执行脚本（可选，但与 artifact 至少有一个，最好都有）
│   ├── artifact/             # 参考交付物（如 Word、Excel、PDF，可选）
│   └── solution_prompt.md    # 参考解题思路（可选）
└── tests/
    ├── test.sh               # Verifier 入口：判 Pass/Fail (0/1)
    ├── expected.json         # Ground Truth（可选，可集成进 test.sh）
    ├── rubric.json           # 评分标准（可选，可集成进 grade.py）
    └── grade.py              # 按 Rubric 打 0–100 分
```

- `instruction.md` 必须明确输入文件路径、输出文件路径和文件命名要求；Agent 只能看到任务允许的输入，不能看到 `solution/` 里的参考答案。
- `environment/data/` 要放全全部输入材料，Task 才能独立完成。
- 商业专业软件优先开源替代、免费 License 或合法试用，要保证 Benchmark 长期、稳定、可重复运行。
- `solution/` 里的 artifact 和 solve.sh 至少有一个，最好都有。

## 3. Rubric 与评分

- EFE 原则上每个 Task 包含 25–40 条细粒度 Rubric Criteria：专家先给约 10 条核心专业指标，Brew Factory 扩展成 25–40 条，专家再审核。
- Rubric 三类指标：
  - Hard Constraints（硬过滤）：必须客观，Pass/Fail，可由一条一票否决；
  - Expert Criteria（专家指标）：主观 + 客观，评估专业正确性、完整性和质量；
  - Automated Checks（自动化指标）：必须客观、可程序化验证。
- 采用加权评分（Weighted Scoring），不同指标按重要程度分配不同权重，不是平均分。
- Rubric 是 Sample/Task-level 的，针对这个 Task 的输入和真值来写，不是整个 Domain 的通用模板。
- Pass/Fail 和 Rubric Score 是两个不同指标：Task pass 当且仅当所有 rubrics 为 pass（得 100 分）；Task Reward = 各 Rubric Score 的加权平均，用于难度参考。
- `grade.py` 按 Rubric 权重实现打分（0–100）。优先客观、可程序验证的评分，避免过于主观、high-level 的 LLM-as-a-Judge；主观项由专家制定，可用 Codex gpt-6.1 sol high 作为评分 LLM，并由专家抽查校准。
- 主观项不要简单按「是否与标准答案一致」判分，要看数据准确性、分析逻辑和结论是否有依据。

## 4. Rollout、Trajectory 与归档

- Task 生产阶段的模型测试：GPT-6.2 Sol High（Codex harness）和 Claude Opus 5.5 High（ClaudeCode harness）；每个 Task 原则上 2 次 Rollout（各一次，或一个模型两次）。
- 正式 Benchmark Evaluation：约 10 个 LLM、15–18 种配置，每种配置 3 次独立 Rollout。
- Trajectory 的作用：给 LLM 训练提供数据、检查 Rubric 评分是否准确、分析失败原因、判断难度和质量。
- 归档结构：
  ```
  task/trials/<model-config>/trial-1/
      agent/trajectory.json      # 本次 Rollout 的完整执行轨迹
      agent/artifacts/           # 本次生成的交付物
      verifier/result.json
      verifier/reward.json       # 本次 Rubric 评分及 Pass/Fail
  task/trials/<model-config>/result.json   # 该模型所有 Trials 的通过率、平均分、执行状态
  ```
- 成功和失败的运行都要归档；记录运行时间、消耗的 token 数（输入含 cache、输出、cache 命中）。
- 每次 Trail 独立保存 Trajectory、Artifact、Reward；每个模型只保留一个模型级 `result.json`。

## 5. 返修机制（质检结论的口径）

- 第一类失败：Task 缺必要材料、有很明显错误或无法转换成可执行任务 → 交 Domain Lead 补材料并返修。
- 第三类质量不达标：Rollout 后发现通过率过高、难度不足，或 Rubric 有问题 → 交 Domain Lead 改任务或改评分标准，再重新验证。

## 6. 提交要求

- 提交题目时附上出题人的姓名和邮箱（高校可用课题组邮箱 + Lab 名；企业可用公司邮箱 + 公司名），用于返修追溯和开源署名。
- Task 命名按 taxonomy。
