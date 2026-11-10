# 模板

新运行主要填写[assignment_spec.template.json](assignment_spec.template.json)，通过init解析课程默认、单题覆盖和材料，生成完整基础assignment。所有占位符和必要空值必须填全；Agent负责填写，不把技术工作转交用户。

- [题目核对与细则](题目核对与评分细则.template.md)：补齐每个小问及独立计算的完成要求，允许显式选中的课程默认和单题覆盖。
- [运行范围](run_scope.template.json)：记录当前用户授权；没有授权不能开始评分。
- [本机环境](environment.template.json)：字段参考，优先使用doctor探测后保存environment.local.json。
- [本次模型配置](模型配置.template.md)：主控一次整理用户指定的数学/辅助子Agent模型与强度、升级范围；加入spec.materials冻结，不要求token总开销统计。
- [初判/复核检查记录](audit.template.json)、[独立观察](blind_notes.template.json)：实际字段见[配置与检查记录示例](配置与检查记录示例.md)。
- [基础主记录示例](student_record.example.json)、[基础复核示例](review.example.json)：仅演示基础schema字段，仍须配套audit、真实绑定和阶段接收。
- [基础assignment模板](assignment.template.json)：纯库调用或其他适配时使用，不含课程默认。
- [裁定案例](裁定案例.template.md)、[恢复交接](恢复交接.template.md)：保留必要事实和版本。
- [评分提问与模式](评分提问与模式.template.md)：拿不准的扣分及时保存并提问，真实答复后追加范围明确的扣分/不扣分模式。
- [改进观察](改进观察.template.md)：判题时立即记录框架问题、复现上下文及证据，私有观察与匿名公开例分开。

示例、模板中的图像路径和阅读声明都不代表真实看图；正式处理只填实际收到并研读过的证据。
