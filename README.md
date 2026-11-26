# 教材培训的席位、替课与完成凭证

本项目资料用于跨单位交接演练。记录和名称均为合成，时间、角色与对象编号在同一份资料内保持原始对应。

## 资料格式

`data/` 按来源分存 UTF-8 JSON 对象数组，`data/format.json` 描述各来源字段、引用和单号作用域。对象中的空值表示材料未提供相应事实，具体含义见后文。

所有场次时段使用带区时偏移的半开时间区间，子教段可以是窗口的一部分。needs 的 possible_windows 是学校提出的适合范围，最终到课由教师本人确认，在跨校重叠时以本人确认统一约束实际占位。curriculum 的 prior_accepted 仅认可同单元的指定旧版有效完成记录。tutors 的资格以教材版次与单元共同定位，venues 容量与教学方式同时约束席位，若场次拆段须分段核对实际授课。后续到课上报分别提供原场次号、教段、教师、实际时间和上报来源，服务可以据此和实际授课证据核对。

## 本地使用

使用 Python 3.11.2 标准库。检查样例数据及随附的本地接口契约时，在本项目根目录运行：

```bash
python3 -m unittest discover -s tests -v
```

### 长期运行的后端

`training_center/` 是长期使用的后端：以 SQLite 保存申报、场次、席位、到课与完成凭证，
对外提供学校、教师、中心三类视角。启动方式：

```bash
python3 -m training_center.server --db training.db --data data --port 8080
```

首次启动会把 `data/` 的合成资料导入数据库，之后按业务规则增量处理。
接口与错误码见 [`docs/backend-contract.md`](docs/backend-contract.md)。
