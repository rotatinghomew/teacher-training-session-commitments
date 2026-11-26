"""教材培训的席位、替课与完成凭证：长期使用的后端。

核心约束（对应资料中的口径）：
- 学校按实际任教课程与教材版次申报，教师本人确认可参加的窗口；
- 中心按课程、缺项与允许的教学方式发布要求，既有完成记录按同单元旧版认可；
- 同一教师的重叠时段只占一个需要到场的席位；
- 场次须同时满足教室/远程席位、分段教员资质与允许人数；
- 已确认给教师的安排不因另校追加需求被挪动；
- 开课后按授课负责人与到课记录确认实际完成单元，保留原始开班事实。
"""

from .service import TrainingService, TrainingError
from .storage import Store

__all__ = ["TrainingService", "TrainingError", "Store"]
