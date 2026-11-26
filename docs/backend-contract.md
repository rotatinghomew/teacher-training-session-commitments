# 后端接口契约

本服务把 `data/` 的合成资料导入 SQLite，按业务规则提供学校、教师、中心三类视角。
标准库实现，无第三方依赖；错误统一返回 409 + 稳定 `code`。

## 启动

```bash
python3 -m training_center.server --db training.db --data data --port 8080
```

首次启动会把 `data/` 中尚不存在的对象写入数据库；已有对象不会重复导入。
`--db :memory:` 可用于一次性演练。

## 错误约定

```json
{"code": "seat_requirements_unmet", "message": "无法确认席位：……", "details": {"problems": ["……"]}}
```

常见错误码：

| code | 含义 |
| --- | --- |
| `school_not_affiliated` | 学校不在教师任教学校列表 |
| `unknown_curriculum_unit` | 版次下不存在该单元 |
| `not_your_need` | 只能操作本人的申报 |
| `window_outside_request` | 教师确认窗口不在学校提出范围内 |
| `session_requirements_unmet` | 场地/方式/容量/教段/讲师/负责人任一不满足 |
| `session_not_open` | 场次尚未确认开班 |
| `session_not_covering_unit` | 场次不覆盖要报的单元 |
| `unit_not_in_need` | 单元不在申报范围 |
| `seat_requirements_unmet` | 未确认窗口或与本人到场安排重叠 |
| `session_full` | 场次满员（未开候补时） |
| `substitute_missing_original_units` | 替课漏掉原教段单元 |
| `tutor_edition_mismatch` / `tutor_lacks_unit` | 替课讲师版次/单元不符 |
| `window_not_teacher_confirmed` | 改派目标窗口未经教师本人确认 |
| `no_original_seat` | 到课上报折进非原场次 |
| `actual_time_outside_window` | 授课上报时间不在原场次安排 |
| `duplicate_need` / `duplicate_session` / `duplicate_report` | 单号重复 |

## 接口

### 学校视角

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `POST` | `/needs` | 申报：`need_id, school, teacher_id, edition, units, possible_windows` |
| `GET` | `/needs/{need_id}` | 单份申报的免修、已安排、缺项、已确认窗口 |
| `GET` | `/schools/{school}/needs` | 本校全部申报 |
| `GET` | `/schools/{school}/sessions/{session_id}` | 只返回本校教师相关席位/凭证 |

`need_status` 的 `exempt_units` 只统计本申报涉及的单元；`missing_units` 为尚未免修、
尚无认可凭证、也尚未安排进有效席位的单元。

### 教师视角

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `POST` | `/needs/{need_id}/confirm` | 本人确认窗口：`teacher_id, window_id` |
| `GET` | `/teachers/{teacher_id}/agenda?on=YYYY-MM-DD` | 当日场次、场地、分段与缺项 |
| `GET` | `/teachers/{teacher_id}/proofs?edition=...` | 完成凭证 |

同一教师被多校申报时，`agenda` 汇总全部申报的缺项；到场席位在重叠时段只允许一个。

### 中心视角

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/center` | 草稿/已确认/受影响场次、待改派席位、候补、互斥选择 |
| `GET` | `/contention` | 相互排斥的待履行安排（草稿场次 + 候补） |
| `GET` | `/sessions/{session_id}` | 场次详情 |
| `POST` | `/sessions` | 建草稿场次（可带 `segments`） |
| `POST` | `/sessions/{session_id}/segments` | 追加教段 |
| `POST` | `/sessions/{session_id}/confirm` | 确认开班，可传 `capacity` |
| `POST` | `/sessions/{session_id}/open` | 开课 |
| `POST` | `/sessions/{session_id}/seats` | 报名：`seat_id, teacher_id, need_id, units?` |
| `POST` | `/sessions/{session_id}/demand` | 另校追加需求（不挪动既有安排） |
| `POST` | `/sessions/{session_id}/teaching` | 授课上报 |
| `POST` | `/sessions/{session_id}/attendance` | 到课上报：`kind` 为 `attendance`/`signin` |
| `POST` | `/sessions/{session_id}/finalize` | 核对并签发凭证 |
| `POST` | `/seats/{seat_id}/release` | 释放席位并提升候补 |
| `POST` | `/seats/{seat_id}/reassign` | 改派：`new_session_id` |
| `POST` | `/venues/{venue_id}/close` | 教室关闭：`window_id?, reason?` |
| `POST` | `/tutors/{tutor_id}/withdraw` | 讲师退出 |
| `POST` | `/segments/{segment_id}/substitute` | 替课：`tutor_id, units?, start?, end?` |
| `POST` | `/records/{record_id}/revise` | 更正既有记录：`reason` 及新值 |

## 核心规则

- **免修**：同单元，且记录版次等于目标版次或命中 `curriculum.prior_accepted`。
- **确认窗口**：教师本人确认，必须落在学校提出的 `possible_windows` 内；跨校申报以本人确认统一约束。
- **开班**：场地可用且在窗口内、方式与要求一致、人数不超场地容量、每个教段讲师版次与单元齐全、
  所有单元被覆盖、有且仅有可用的授课负责人，且不与其他已安排场次在实际时间上冲突场地/讲师。
- **占位**：同一教师同一场次只占一个席位；重叠实际时段的到场席位只能一个（远程可并行）；
  跨校申报挂在同一席位，不重复占位。
- **已确认保障**：追加需求只会在容量内接人，不移动已确认席位、场地或讲师。
- **变动**：教室关闭/讲师退出后，仍能履行的教段保留；只有受影响的已确认席位转 `needs_reassignment`，
  并带出教师本人确认过的窗口，供改派。
- **互斥**：草稿场次与候补在实际时段共享场地/讲师，或同一教师跨班候补到场席位，均在 `contention` 中呈现。
- **完成**：授课上报须对上原场次、原教段与原安排时间；只有签到不计完成；现场已开班但某段无人具备资质时，
  其他有效单元的授课与到课仍签发凭证。
- **凭证**：凭证保留开班事实快照（场次、窗口、场地、教段、席位、上报号、完成单元）。
  `proof_applicability` 在教材换版或记录更正后指出仍适用/需补课的单元。
- **更正**：`records` 的每次修改都写入 `record_revisions`，保留修改前快照。
