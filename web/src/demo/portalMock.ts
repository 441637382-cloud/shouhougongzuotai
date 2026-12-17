import { MockHttpError } from "./httpError";
import { handleDuty } from "./dutyMock";
import { handleChanges } from "./changeMock";
import { handleEdTasks } from "./edMock";
import { handleGovernance } from "./governanceMock";
import { handleBoard } from "./boardMock";
import { handleIncidents } from "./incidentMock";
import { handleTeamStats } from "./teamMock";
import { handleDashboard } from "./dashboardMock";
import { edVersionDirectory, handleVersions } from "./versionsMock";
type Row = Record<string, any>;
type Me = {
  name: string;
  email: string;
  username: string;
  role: "admin" | "support" | "developer";
};
type Product = "数开平台" | "有数BI";
type TaskSeed = {
  customer: number;
  product: Product;
  title: string;
  description: string;
  status: string;
  owner: string;
  publisher: string;
  category: string;
  score: number;
  due: number;
  amount: number;
  months: number;
  /** 不写就是非售前 */
  stage?: "售前";
};
type EnvSeed = {
  type: string;
  line: string;
  version?: number;
  confirmed?: boolean;
  archived?: boolean;
  /** 有数BI 已确认的版本（由 BI 运维任务验证过） */
  bi?: string;
};
type WorkspaceSeed = {
  customer: number;
  product: Product;
  ops: string;
  remark: string;
  envs: EnvSeed[];
  noDocs?: boolean;
};
type LicenseSeed = {
  customer: number;
  product: Product;
  status: string;
  starts: number | null;
  ends: number | null;
  project: string;
  nodes: number;
  modules: string[];
  imported: number;
  operator: string;
};
const people = [
  ["李四", "lisi"], ["姜瑜", "jiangyu"], ["宋奔", "songben"], ["唐已杰", "tangyijie"],
  ["陆宣任", "luxuanren"], ["胡耀民", "huyaomin"], ["林涛", "lintao"]
] as const;
const CUSTOMERS = [
  {
    id: 1, name: "示例星河制造", group: "制造"
  },
  {
    id: 2, name: "示例云杉物流", group: "物流"
  },
  {
    id: 3, name: "示例青岚科技", group: "科技"
  },
  {
    id: 4, name: "示例远帆能源", group: "能源"
  },
  {
    id: 5, name: "示例山川零售", group: "零售"
  },
  {
    id: 6, name: "示例海岳汽车", group: "制造"
  },
  {
    id: 7, name: "示例晨光医药", group: "医药"
  },
  {
    id: 8, name: "示例云岭农业", group: "农业"
  },
  {
    id: 9, name: "示例锦程供应链", group: "物流"
  },
  {
    id: 10, name: "示例松石电子", group: "制造"
  },
  {
    id: 11, name: "示例银杏食品", group: "食品"
  },
  {
    id: 12, name: "示例白露数据", group: "科技"
  },
] as const;
const PROJECT_SEEDS = [
  {
    customer: 1, name: "生产数据治理建设", sign: "新签", agent: "否", lines: "数开平台", months: 12, closing: "验收完成", closed: -300
  },
  {
    customer: 1, name: "经营分析平台扩容", sign: "复购", agent: "是", lines: "有数BI,知数", months: 24, closing: "双方确认", closed: 0
  },
  {
    customer: 2, name: "物流数据中台", sign: "新签", agent: "是", lines: "数开平台,实时计算", months: 12, closing: "验收完成", closed: -160
  },
  {
    customer: 3, name: "研发效能看板", sign: "复购", agent: "否", lines: "有数BI", months: 6, closing: "服务到期", closed: 0
  },
  {
    customer: 4, name: "能源调度数据平台", sign: "新签", agent: "否", lines: "数开平台,NDH", months: 36, closing: "双方确认", closed: 0
  },
  {
    customer: 4, name: "集团经营驾驶舱", sign: "复购", agent: "是", lines: "有数BI,ChatBI", months: 12, closing: "验收完成", closed: -60
  },
  {
    customer: 5, name: "零售门店分析", sign: "新签", agent: "是", lines: "有数BI,知数", months: 24, closing: "验收完成", closed: 0
  },
  {
    customer: 6, name: "汽车供应链集成", sign: "新签", agent: "否", lines: "数开平台,数据服务", months: 18, closing: "双方确认", closed: 0
  },
  {
    customer: 7, name: "医药质量分析", sign: "复购", agent: "否", lines: "有数BI", months: 12, closing: "服务到期", closed: -25
  },
  {
    customer: 7, name: "研发数据平台", sign: "新签", agent: "是", lines: "数开平台", months: 24, closing: "验收完成", closed: 0
  },
  {
    customer: 8, name: "农业产销数据治理", sign: "新签", agent: "否", lines: "数开平台,标签画像", months: 12, closing: "双方确认", closed: 0
  },
  {
    customer: 9, name: "供应链运营报表", sign: "复购", agent: "是", lines: "有数BI,指标平台", months: 6, closing: "服务到期", closed: 0
  },
  {
    customer: 10, name: "电子制造数据平台", sign: "新签", agent: "否", lines: "数开平台", months: 36, closing: "验收完成", closed: -80
  },
  {
    customer: 11, name: "食品销售分析", sign: "复购", agent: "否", lines: "有数BI,ChatBI", months: 12, closing: "双方确认", closed: 0
  },
  {
    customer: 12, name: "数据服务试点", sign: "新签", agent: "是", lines: "数据服务", months: 6, closing: "验收完成", closed: 0
  },
] as const;
const TASK_SEEDS: TaskSeed[] = [
  {
    customer: 1,
    product: "数开平台",
    title: "V9.2 升级支持",
    description: "核对升级前置条件并协助测试环境升级。生产窗口由客户另行确认。",
    status: "in_progress",
    owner: "李四",
    publisher: "宋奔",
    category: "customer_service",
    score: 4,
    due: 25,
    amount: 0,
    months: 12
  },
  {
    customer: 2,
    product: "数开平台",
    title: "年度巡检",
    description: "检查调度、存储容量和告警配置，整理巡检报告。",
    status: "published",
    owner: "",
    publisher: "姜瑜",
    category: "customer_service",
    score: 3,
    due: 18,
    amount: 0,
    months: 12
  },
  {
    customer: 3,
    product: "有数BI",
    title: "报表迁移验收",
    description: "核对迁移后的指标口径和权限，跟进客户验收。",
    status: "completed",
    owner: "姜瑜",
    publisher: "李四",
    category: "customer_service",
    score: 3,
    due: -20,
    amount: 0,
    months: 6
  },
  {
    customer: 4,
    product: "数开平台",
    title: "集群扩容方案确认",
    description: "等待客户提供资源配额，确认扩容实施窗口。",
    status: "blocked",
    owner: "陆宣任",
    publisher: "宋奔",
    category: "customer_service",
    score: 4,
    due: 12,
    amount: 0,
    months: 12
  },
  {
    customer: 5,
    product: "有数BI",
    title: "数据集定时更新失败排查",
    description: "检查调度日志与数据源连接，定位间歇性更新失败。",
    status: "in_progress",
    owner: "姜瑜",
    publisher: "唐已杰",
    category: "customer_service",
    score: 5,
    due: 7,
    amount: 0,
    months: 12
  },
  {
    customer: 6,
    product: "数开平台",
    title: "离线任务运行缓慢排查",
    description: "分析任务队列和资源使用，给出调度优化建议。",
    status: "in_progress",
    owner: "宋奔",
    publisher: "李四",
    category: "customer_service",
    score: 4,
    due: 16,
    amount: 0,
    months: 18
  },
  {
    customer: 7,
    product: "有数BI",
    title: "知识问答配置支持",
    description: "协助梳理指标同义词并验证常用问句。",
    status: "published",
    owner: "",
    publisher: "姜瑜",
    category: "customer_service",
    score: 2,
    due: 30,
    amount: 0,
    months: 12,
    stage: "售前"
  },
  {
    customer: 8,
    product: "数开平台",
    title: "数据源连接异常排查",
    description: "核对连接配置与网络连通情况，记录处理结果。",
    status: "completed",
    owner: "李四",
    publisher: "陆宣任",
    category: "customer_service",
    score: 3,
    due: -10,
    amount: 0,
    months: 12
  },
  {
    customer: 9,
    product: "有数BI",
    title: "大屏发布问题排查",
    description: "检查大屏权限与访问路径，协助客户完成发布。",
    status: "in_progress",
    owner: "姜瑜",
    publisher: "宋奔",
    category: "customer_service",
    score: 2,
    due: 9,
    amount: 0,
    months: 6
  },
  {
    customer: 10,
    product: "数开平台",
    title: "任务调度告警处理",
    description: "排查夜间失败任务，补跑并确认依赖关系。",
    status: "in_progress",
    owner: "李四",
    publisher: "姜瑜",
    category: "customer_service",
    score: 4,
    due: 5,
    amount: 0,
    months: 12
  },
  {
    customer: 11,
    product: "有数BI",
    title: "报表导出异常排查",
    description: "复现导出异常并核对浏览器和模板配置。",
    status: "completed",
    owner: "宋奔",
    publisher: "李四",
    category: "customer_service",
    score: 2,
    due: -15,
    amount: 0,
    months: 12
  },
  {
    customer: 1,
    product: "有数BI",
    title: "经营驾驶舱权限梳理",
    description: "核对部门角色及数据权限，完成访问验证。",
    status: "in_progress",
    owner: "李四",
    publisher: "姜瑜",
    category: "customer_service",
    score: 3,
    due: 20,
    amount: 0,
    months: 12
  },
  {
    customer: 4,
    product: "有数BI",
    title: "新员工使用培训",
    description: "围绕自助分析和常用报表开展培训，收集问题。",
    status: "in_progress",
    owner: "姜瑜",
    publisher: "宋奔",
    category: "value_added",
    score: 4,
    due: 28,
    amount: 12000,
    months: 3
  },
  {
    customer: 7,
    product: "数开平台",
    title: "数据开发规范培训",
    description: "讲解任务开发规范，现场演示发布和回滚流程。",
    status: "published",
    owner: "",
    publisher: "陆宣任",
    category: "value_added",
    score: 3,
    due: 35,
    amount: 18000,
    months: 3
  },
  {
    customer: 1,
    product: "数开平台",
    title: "数据血缘梳理",
    description: "整理关键表血缘，输出数据链路清单。",
    status: "in_progress",
    owner: "唐已杰",
    publisher: "李四",
    category: "value_added",
    score: 5,
    due: 45,
    amount: 36000,
    months: 6
  },
  {
    customer: 2,
    product: "数开平台",
    title: "实时同步链路巡检",
    description: "检查同步延迟与失败重试，提交巡检结论。",
    status: "completed",
    owner: "陆宣任",
    publisher: "姜瑜",
    category: "value_added",
    score: 3,
    due: -45,
    amount: 9000,
    months: 1
  },
  {
    customer: 3,
    product: "有数BI",
    title: "报表迁移",
    description: "迁移研发周报并逐项对比指标，交付迁移清单。",
    status: "in_progress",
    owner: "姜瑜",
    publisher: "李四",
    category: "value_added",
    score: 5,
    due: 40,
    amount: 48000,
    months: 6
  },
  {
    customer: 4,
    product: "数开平台",
    title: "灾备切换演练",
    description: "准备切换检查表，等待客户确认演练时间。",
    status: "published",
    owner: "",
    publisher: "胡耀民",
    category: "value_added",
    score: 5,
    due: 50,
    amount: 30000,
    months: 3
  },
  {
    customer: 5,
    product: "有数BI",
    title: "驻场保障（双十一）",
    description: "保障活动期间报表刷新及大屏展示，汇总保障记录。",
    status: "completed",
    owner: "姜瑜",
    publisher: "宋奔",
    category: "value_added",
    score: 5,
    due: -28,
    amount: 28000,
    months: 2
  },
  {
    customer: 6,
    product: "数开平台",
    title: "数据质量规则配置",
    description: "配置核心字段校验规则并验证告警通知。",
    status: "in_progress",
    owner: "宋奔",
    publisher: "唐已杰",
    category: "value_added",
    score: 4,
    due: 22,
    amount: 25000,
    months: 4
  },
  {
    customer: 7,
    product: "有数BI",
    title: "季度使用回访",
    description: "了解分析人员使用情况，整理培训需求。",
    status: "published",
    owner: "",
    publisher: "姜瑜",
    category: "customer_service",
    score: 2,
    due: 32,
    amount: 0,
    months: 12
  },
  {
    customer: 8,
    product: "数开平台",
    title: "生产环境巡检",
    description: "检查服务状态、磁盘水位和备份记录。",
    status: "completed",
    owner: "李四",
    publisher: "胡耀民",
    category: "value_added",
    score: 3,
    due: -35,
    amount: 10000,
    months: 1
  },
  {
    customer: 9,
    product: "有数BI",
    title: "指标口径核对",
    description: "与客户业务人员核对销售指标口径，更新说明。",
    status: "blocked",
    owner: "姜瑜",
    publisher: "宋奔",
    category: "value_added",
    score: 3,
    due: 14,
    amount: 15000,
    months: 2
  },
  {
    customer: 10,
    product: "数开平台",
    title: "历史任务清理",
    description: "盘点长期未运行任务，待客户确认清理范围。",
    status: "in_progress",
    owner: "李四",
    publisher: "陆宣任",
    category: "value_added",
    score: 2,
    due: 26,
    amount: 8000,
    months: 2
  },
  {
    customer: 11,
    product: "有数BI",
    title: "销售看板优化",
    description: "优化门店筛选和图表加载，提交调整说明。",
    status: "completed",
    owner: "林涛",
    publisher: "李四",
    category: "value_added",
    score: 4,
    due: -12,
    amount: 22000,
    months: 3
  },
  {
    customer: 1,
    product: "有数BI",
    title: "月报订阅检查",
    description: "核对订阅接收人和发送计划，验证月初推送。",
    status: "published",
    owner: "",
    publisher: "宋奔",
    category: "value_added",
    score: 2,
    due: 17,
    amount: 6000,
    months: 1
  },
  {
    customer: 2,
    product: "数开平台",
    title: "生产版本升级评估",
    description: "检查插件兼容性和回退条件，形成升级建议。",
    status: "in_progress",
    owner: "陆宣任",
    publisher: "胡耀民",
    category: "value_added",
    score: 4,
    due: 38,
    amount: 16000,
    months: 2
  },
  {
    customer: 3,
    product: "有数BI",
    title: "仪表板样式调整",
    description: "根据客户反馈调整指标展示，确认最终效果。",
    status: "completed",
    owner: "唐已杰",
    publisher: "姜瑜",
    category: "value_added",
    score: 2,
    due: -8,
    amount: 7000,
    months: 1
  },
  {
    customer: 4,
    product: "数开平台",
    title: "数据服务接口联调",
    description: "协助核对接口参数和调用结果，完成联调记录。",
    status: "in_progress",
    owner: "陆宣任",
    publisher: "李四",
    category: "value_added",
    score: 4,
    due: 19,
    amount: 26000,
    months: 4,
    stage: "售前"
  },
  {
    customer: 5,
    product: "有数BI",
    title: "门店分析培训",
    description: "培训区域管理员使用筛选和钻取，并答疑。",
    status: "published",
    owner: "",
    publisher: "姜瑜",
    category: "value_added",
    score: 3,
    due: 24,
    amount: 14000,
    months: 2
  },
  {
    customer: 6,
    product: "数开平台",
    title: "接口权限核查",
    description: "检查服务账号的接口授权，等待客户安全团队反馈。",
    status: "blocked",
    owner: "宋奔",
    publisher: "李四",
    category: "value_added",
    score: 3,
    due: 11,
    amount: 11000,
    months: 2
  },
  {
    customer: 7,
    product: "数开平台",
    title: "采集任务部署",
    description: "部署采集任务并核对首批数据完整性。",
    status: "completed",
    owner: "唐已杰",
    publisher: "陆宣任",
    category: "value_added",
    score: 4,
    due: -18,
    amount: 19000,
    months: 3
  },
  {
    customer: 8,
    product: "数开平台",
    title: "主数据同步检查",
    description: "核对主数据同步周期，分析少量失败记录。",
    status: "in_progress",
    owner: "李四",
    publisher: "宋奔",
    category: "value_added",
    score: 3,
    due: 15,
    amount: 13000,
    months: 2
  },
  {
    customer: 9,
    product: "有数BI",
    title: "数据集性能优化",
    description: "分析慢查询并调整数据集配置，复核刷新耗时。",
    status: "completed",
    owner: "姜瑜",
    publisher: "唐已杰",
    category: "value_added",
    score: 4,
    due: -6,
    amount: 21000,
    months: 3
  },
  {
    customer: 10,
    product: "数开平台",
    title: "运维交接培训",
    description: "介绍日常巡检和常见告警处理，交付操作清单。",
    status: "published",
    owner: "",
    publisher: "胡耀民",
    category: "value_added",
    score: 3,
    due: 42,
    amount: 12000,
    months: 2
  },
  {
    customer: 11,
    product: "有数BI",
    title: "权限调整与回归",
    description: "调整区域数据权限并与客户共同回归验证。",
    status: "completed",
    owner: "林涛",
    publisher: "李四",
    category: "value_added",
    score: 3,
    due: -3,
    amount: 9000,
    months: 1
  },
];
const WORKSPACE_SEEDS: WorkspaceSeed[] = [
  {
    customer: 1, product: "数开平台", ops: "唐已杰", remark: "生产变更须提前两个工作日预约。", envs: [{
      type: "PROD", line: "制造", version: 2, confirmed: false
    }, {
      type: "TEST", line: "制造", version: 1
    }, {
      type: "PROD", line: "供应链", version: 3
    }]
  },
  {
    customer: 1, product: "有数BI", ops: "林涛", remark: "月初报表刷新期间避免调整数据集。", envs: [{ type: "PROD", line: "经营" }, { type: "TEST", line: "经营" }]
  },
  {
    customer: 2, product: "数开平台", ops: "胡耀民", remark: "夜间调度结束后安排巡检。", envs: [{
      type: "PROD", line: "物流", version: 3
    }, {
      type: "TEST", line: "物流", version: 2
    }]
  },
  {
    customer: 3, product: "有数BI", ops: "林涛", remark: "", noDocs: true, envs: [{ type: "PROD", line: "研发" }, { type: "TEST", line: "研发" }]
  },
  {
    customer: 4, product: "数开平台", ops: "", remark: "灾备演练需业务和运维共同参加。", envs: [{
      type: "PROD", line: "调度", version: 4
    }, {
      type: "TEST", line: "调度", version: 2
    }, {
      type: "DR", line: "调度", version: 4
    }]
  },
  {
    customer: 4, product: "有数BI", ops: "唐已杰", remark: "", envs: [{ type: "PROD", line: "集团" }, { type: "TEST", line: "集团" }]
  },
  {
    customer: 5,
    product: "有数BI",
    ops: "胡耀民",
    remark: "大促期间安排专人值守。",
    envs: [{ type: "PROD", line: "门店", bi: "V10.0-Update09" }, { type: "TEST", line: "门店" }, { type: "SIM", line: "门店" }]
  },
  {
    customer: 6, product: "数开平台", ops: "唐已杰", remark: "", envs: [{ type: "PROD", line: "供应链" }, {
      type: "TEST", line: "供应链", version: 3
    }]
  },
  {
    customer: 7, product: "有数BI", ops: "林涛", remark: "质量报表由业务负责人复核。", envs: [{ type: "PROD", line: "质量" }, { type: "TEST", line: "质量" }]
  },
  {
    customer: 7, product: "数开平台", ops: "胡耀民", remark: "", envs: [{
      type: "PROD", line: "研发", version: 5
    }, {
      type: "TEST", line: "研发", version: 4
    }, {
      type: "TEST", line: "旧研发", version: 6, archived: true
    }]
  },
  {
    customer: 8, product: "数开平台", ops: "唐已杰", remark: "", envs: [{
      type: "PROD", line: "产销", version: 6
    }, {
      type: "TEST", line: "产销", version: 5
    }]
  },
  {
    customer: 9, product: "有数BI", ops: "林涛", remark: "", envs: [{ type: "PROD", line: "运营" }, { type: "TEST", line: "运营" }]
  },
  {
    customer: 10, product: "数开平台", ops: "胡耀民", remark: "", envs: [{
      type: "PROD", line: "制造", version: 3
    }, {
      type: "TEST", line: "制造", version: 1
    }]
  },
  {
    customer: 11, product: "有数BI", ops: "唐已杰", remark: "", envs: [{ type: "PROD", line: "销售" }, { type: "TEST", line: "销售" }]
  },
];
const LICENSE_SEEDS: LicenseSeed[] = [
  {
    customer: 1,
    product: "数开平台",
    status: "valid",
    starts: -150,
    ends: 210,
    project: "生产数据治理建设",
    nodes: 8,
    modules: ["EasyDev", "EasyData"],
    imported: -150,
    operator: "李四"
  },
  {
    customer: 2,
    product: "数开平台",
    status: "expiring",
    starts: -300,
    ends: 15,
    project: "物流数据中台",
    nodes: 4,
    modules: ["EasyStream"],
    imported: -120,
    operator: "陆宣任"
  },
  {
    customer: 3,
    product: "有数BI",
    status: "expired",
    starts: -400,
    ends: -10,
    project: "研发效能看板",
    nodes: 2,
    modules: ["有数BI"],
    imported: -210,
    operator: "姜瑜"
  },
  {
    customer: 4,
    product: "数开平台",
    status: "not_started",
    starts: 10,
    ends: 375,
    project: "能源调度数据平台",
    nodes: 12,
    modules: ["EasyDev", "EasyStream"],
    imported: -20,
    operator: "胡耀民"
  },
  {
    customer: 5,
    product: "有数BI",
    status: "invalid",
    starts: -60,
    ends: 200,
    project: "零售门店分析",
    nodes: 6,
    modules: ["有数BI", "知数"],
    imported: -90,
    operator: "姜瑜"
  },
  {
    customer: 6,
    product: "数开平台",
    status: "valid",
    starts: -180,
    ends: 7300,
    project: "汽车供应链集成",
    nodes: 16,
    modules: ["EasyData", "EasyStream"],
    imported: -180,
    operator: "宋奔"
  },
  {
    customer: 7,
    product: "有数BI",
    status: "unknown",
    starts: null,
    ends: null,
    project: "医药质量分析",
    nodes: 3,
    modules: ["ChatBI"],
    imported: -60,
    operator: "林涛"
  },
  {
    customer: 10,
    product: "数开平台",
    status: "valid",
    starts: -90,
    ends: 300,
    project: "电子制造数据平台",
    nodes: 10,
    modules: ["EasyDev"],
    imported: -75,
    operator: "李四"
  },
  {
    customer: 11,
    product: "有数BI",
    status: "valid",
    starts: -45,
    ends: 320,
    project: "食品销售分析",
    nodes: 5,
    modules: ["有数BI", "ChatBI"],
    imported: -45,
    operator: "林涛"
  },
];
const now = () => new Date().toISOString();
const day = (n: number) => new Date(Date.now() + n * 86400000).toISOString();
const zero = "0001-01-01T00:00:00Z";
const ok = (data: unknown) => ({ data, error: null });
const clone = <T,>(x: T): T => JSON.parse(JSON.stringify(x)) as T;
const page = (items: Row[], q: URLSearchParams) => {
  const p = Math.max(1, Number(q.get("page")) || 1);
  const size = Math.max(1, Number(q.get("page_size")) || 20);
  return { items: items.slice((p - 1) * size, p * size), total: items.length };
};
const match = (v: unknown, s: string | null) => !s || String(v ?? "").toLowerCase().includes(s.toLowerCase());
let seq = 1000;
const next = () => ++seq;
// ED版本目录和版本台账共用一份（versionsMock）：编号 1–8 依次是 V10.4.0、V10.3.0、V10.2.0、V9.4.0、V8.3.0、V8.2.0、V7.2.0、V7.0.0
const versions = edVersionDirectory;
let tags: {
  id: number;
  name: string;
  group: string;
  description: string;
  created_at: string;
}[] = CUSTOMERS.map(customer => ({
  ...customer, description: "虚构演示客户", created_at: day(-300)
}));
let projects = PROJECT_SEEDS.map((p, index) => {
  const customer = CUSTOMERS.find(c => c.id === p.customer)!;
  return {
    id: index + 1, source_id: null, project_no_oa: `DEMO-${String(index + 1).padStart(4, "0")}`,
    simple_name: customer.name as string, project_name: p.name as string, company_name: customer.name as string, create_time: day(-360),
    is_agent: p.agent, sign_type: p.sign, product_lines: p.lines as string, closing_standard: p.closing as string,
    closing_time: p.closed ? day(p.closed) : "", maintenance_months: p.months, remark: ""
  };
});
// 还没对应到客户的项目（真实数据里有不少）：发布任务时收在「没对应客户的项目」里
for (const [i, name] of ["示例数据中台维保服务", "示例驱动数据平台维保", "示例集团 BI 订阅续费"].entries()) {
  projects.push({
    id: projects.length + 1, source_id: null, project_no_oa: `DEMO-${String(900 + i)}`,
    simple_name: "", project_name: name, company_name: "", create_time: day(-200 + i * 30),
    is_agent: "否", sign_type: "复购", product_lines: "", closing_standard: "", closing_time: "", maintenance_months: 12, remark: ""
  });
}
let tasks = TASK_SEEDS.map((t, index) => {
  const project = projects.find(p => p.simple_name === CUSTOMERS[t.customer - 1].name
    && p.product_lines.includes(t.product)) ?? projects.find(p => p.simple_name === CUSTOMERS[t.customer - 1].name)!;
  const id = index + 1;
  return {
    id, edit_version: `task-${id}`, publish_batch_id: `batch-${id}`, title: t.title, description: t.description,
    category: t.category, product_type: t.product, status: t.status, task_role: "技术支持", executor: t.owner,
    assignee: t.owner, customer_name: CUSTOMERS[t.customer - 1].name, customer_stage: t.stage ?? "非售前", actual_amount: t.amount,
    shared_months: t.months, score: t.score, project_name: project.project_name, project_no: project.project_no_oa,
    due_at: day(t.due), workflow_instance_id: 0, created_by_id: people.findIndex(p => p[0] === t.publisher) + 1,
    created_by: t.publisher, audit_comment: t.status === "completed" ? "服务已完成，客户已确认。" : "",
    created_at: day(-90), updated_at: day(-2), ...(t.status === "completed" ? { completed_at: day(-2) } : {})
  };
});
let taskLogs: Row[] = [];
let remarks: Row[] = [];
let versionEvents: Row[] = [];
let licenses: Row[] = [];
let licenseEvents: Row[] = [];
const workspaces = new Map<string, Row>();
const requestResults = new Map<string, Row>();
const key = (id: number, product: string) => `${id}:${product}`;
const emptyLicense = () => ({
  confirmed: false, confirmed_by: "", revision: 0
});
const blankInstance = (type: string) => ({
  id: 0, client_key: `default:${type}`, business_line: "",
  environment_type: type, name: type === "PROD" ? "生产环境" : "测试环境", is_primary: false, current_version_id: 0,
  current_version: "", memo: "", documents: null, archived: false, revision: 0, version_confirmed: false,
  version_source: "unknown", version_source_task_id: 0, version_source_title: "", created_at: zero, updated_at: zero,
  created_by: "", updated_by: "", version_registered: false
});
function service(id: number, product: string): Row {
  const customer = tags.find(tag => tag.id === id)?.name;
  const task = tasks.find(t =>
    t.customer_name === customer && t.product_type === product && t.category === "customer_service"
  );
  const state = !task ? "unlinked" : task.status === "blocked" ? "unknown" : task.status;
  const tech = task?.executor || "";
  return {
    product_type: product, state, tech_support: tech, ops_support: "", tech_support_source: tech ? "task" : "missing",
    ops_support_source: "missing", service_count: task ? 1 : 0, source_task_count: task ? 1 : 0,
    counts: {
      in_progress: +(state === "in_progress"), published: +(state === "published"),
      completed: +(state === "completed"), unknown: +(state === "unknown")
    }, task_ids: task ? [task.id] : [],
    updated_at: task?.updated_at ?? null
  };
}
function makeWorkspace(id: number, product: string, registered: boolean): Row {
  const s = service(id, product);
  const seed = registered ? WORKSPACE_SEEDS.find(w => w.customer === id && w.product === product) : undefined;
  const url = `https://docs.example.com/demo/${id}/${product === "数开平台" ? "ed" : "bi"}`;
  const docs = seed && !seed.noDocs ? [
    {
      url: `${url}/deploy`, name: "部署手册", scope: "unknown", environment_types: []
    },
    {
      url: `${url}/operations`, name: "运维手册", scope: "unknown", environment_types: []
    },
    {
      url: `${url}/environments`, name: "环境地址", scope: "unknown", environment_types: []
    },
  ] : null;
  // 未建档的数开平台默认给生产、测试两个未保存的环境，和旧系统一样。
  const ws: Row = {
    business_line_options: seed ? [...new Set(seed.envs.map(e => e.line))] : [], customer_id: id,
    customer_name: tags.find(t => t.id === id)?.name ?? "", product_type: product, customer_env_id: seed ? next() : 0,
    env_address: docs ? docs.map(d => d.url).join("\n") : "", documents: docs, tech_support: seed ? s.tech_support : "",
    ops_support: seed?.ops ?? "", deploy_owner: "", remark: seed?.remark ?? "", revision: `revision-${next()}`,
    registered: !!seed, can_manage_versions: false, can_manage_licenses: true, can_delete: false, service_product: s,
    instances: seed ? [] : product === "数开平台" ? [blankInstance("PROD"), blankInstance("TEST")] : [],
    created_at: seed ? day(-180) : zero, updated_at: seed ? day(-3) : zero
  };
  if (seed) {
    ws.instances = seed.envs.map((env, index) => {
      const id = next();
      const version = versions.find(v => v.id === env.version);
      const labels: Record<string, string> = {
        PROD: "生产环境", TEST: "测试环境", DR: "灾备环境", SIM: "仿真环境"
      };
      const instance: Row = {
        ...blankInstance(env.type), id, client_key: `instance:${id}`, business_line: env.line,
        name: labels[env.type], is_primary: index === 0, current_version_id: version?.id ?? 0,
        current_version: version?.version ?? "", memo: env.archived ? "旧环境已下线" : `${env.line}业务环境`,
        documents: docs ? docs.map(({ url, name }) => ({ url, name })) : [], archived: !!env.archived,
        version_confirmed: !!version && env.confirmed !== false, version_source: version ? "ledger" : "unknown",
        version_source_title: version ? "版本台账" : "", license: emptyLicense(), created_at: day(-180),
        updated_at: day(-3), created_by: "李四", updated_by: "李四", version_registered: !!version
      };
      if (product === "有数BI") {
        instance.bi_version = env.bi
          ? { status: "confirmed", version: env.bi, basis: "BI运维任务验证完成", source_at: day(-20) }
          : { reason_code: "no_evidence", status: "pending", reason: "尚无人工确认的版本记录" };
      }
      return instance;
    });
  }
  return ws;
}
function makeLicense(id: number, product: string, instance: Row, seed: LicenseSeed): Row {
  const starts = seed.starts === null ? null : day(seed.starts);
  const ends = seed.ends === null ? null : day(seed.ends);
  const lid = next();
  return {
    id: lid, source_id: `demo-license-${lid}`, source_hash: `demo-${lid}`, content_hash: `demo-${lid}`,
    license_number: `DEMO-LIC-${lid}`, customer_name: tags.find(t => t.id === id)?.name ?? "", project_name: seed.project,
    fpm_number: "", environment_raw: instance.name, environment_type: instance.environment_type,
    environment_name: instance.name, customer_id: id, product_type: product, instance_id: instance.id, starts_at: starts,
    expires_at: ends, source_created_at: day(seed.imported), apply_type: "项目授权", node_size: seed.nodes,
    modules: seed.modules.map(name => ({
      name, kind: "module", starts_at: starts, expires_at: ends,
      period_source: "main", status: seed.status
    })), services: [], status: seed.status, invalid: seed.status === "invalid",
    warnings: [], imported_at: day(seed.imported), imported_by: seed.operator
  };
}
for (const customer of CUSTOMERS) {
  for (const product of ["数开平台", "有数BI"]) {
    const seed = WORKSPACE_SEEDS.find(w => w.customer === customer.id && w.product === product);
    workspaces.set(key(customer.id, product), makeWorkspace(customer.id, product, !!seed));
  }
}
for (const seed of LICENSE_SEEDS) {
  const ws = workspaces.get(key(seed.customer, seed.product))!;
  const instance = ws.instances[0];
  const record = makeLicense(seed.customer, seed.product, instance, seed);
  licenses.push(record);
  instance.license = {
    record, confirmed: true, confirmed_at: day(seed.imported), confirmed_by: seed.operator, revision: 1
  };
}
const REMARK_SEEDS = [
  {
    customer: 1, product: "数开平台", before: "", after: "生产变更需提前预约。", operator: "李四", age: -120
  },
  {
    customer: 1, product: "数开平台", before: "生产变更需提前预约。", after: "生产变更须提前两个工作日预约。", operator: "宋奔", age: -30
  },
  {
    customer: 4, product: "数开平台", before: "", after: "计划开展灾备演练。", operator: "陆宣任", age: -100
  },
  {
    customer: 4, product: "数开平台", before: "计划开展灾备演练。", after: "灾备演练需业务和运维共同参加。", operator: "胡耀民", age: -15
  },
  {
    customer: 5, product: "有数BI", before: "", after: "大促期间安排专人值守。", operator: "姜瑜", age: -40
  },
  {
    customer: 7, product: "有数BI", before: "", after: "质量报表由业务负责人复核。", operator: "林涛", age: -60
  },
] as const;
for (const seed of REMARK_SEEDS) {
  const ws = workspaces.get(key(seed.customer, seed.product))!;
  remarks.unshift({
    id: next(), customer_env_id: ws.customer_env_id, customer_id: seed.customer, product_type: seed.product,
    before: seed.before, after: seed.after, operator_id: people.findIndex(p => p[0] === seed.operator) + 1,
    operator_name: seed.operator, recorded_at: day(seed.age)
  });
}
const VERSION_HISTORY_SEEDS = [
  {
    customer: 1, from: "V9.4.0", to: "V10.3.0", operator: "李四", age: -45
  },
  {
    customer: 2, from: "V9.2.0", to: "V10.2.0", operator: "陆宣任", age: -90
  },
  {
    customer: 7, from: "V8.2.0", to: "V8.3.0", operator: "胡耀民", age: -120
  },
] as const;
for (const seed of VERSION_HISTORY_SEEDS) {
  const ws = workspaces.get(key(seed.customer, "数开平台"))!;
  const instance = ws.instances[0];
  versionEvents.unshift({
    id: next(), instance_id: instance.id, customer_id: seed.customer, customer_name: ws.customer_name,
    environment: instance.name, environment_name: instance.name, kind: "change", result: "success", from_version: seed.from,
    to_version: seed.to, effective_at: day(seed.age), recorded_at: day(seed.age), operator: seed.operator, task_id: 0,
    note: "按计划完成版本升级", affects_current: true
  });
}
const LICENSE_HISTORY_SEEDS = [
  {
    customer: 1, product: "数开平台", previous: "DEMO-LIC-OLD-01", operator: "李四", age: -150
  },
  {
    customer: 2, product: "数开平台", previous: "DEMO-LIC-OLD-02", operator: "陆宣任", age: -120
  },
  {
    customer: 11, product: "有数BI", previous: "DEMO-LIC-OLD-11", operator: "林涛", age: -45
  },
] as const;
for (const seed of LICENSE_HISTORY_SEEDS) {
  const instance = workspaces.get(key(seed.customer, seed.product))!.instances[0];
  licenseEvents.unshift({
    id: next(), customer_id: seed.customer, product_type: seed.product, instance_id: instance.id,
    from_record_id: 0, to_record_id: instance.license.record.id, from_license_number: seed.previous,
    to_license_number: instance.license.record.license_number, action: "import", operator: seed.operator,
    recorded_at: day(seed.age), note: "更新项目授权"
  });
}
function getWorkspace(id: number, product: string): Row {
  if (!tags.some(t => t.id === id) || !["数开平台", "有数BI"].includes(product)) {
    throw new MockHttpError(404, "Not Found");
  }
  const k = key(id, product);
  if (!workspaces.has(k)) {
    workspaces.set(k, makeWorkspace(id, product, false));
  }
  return workspaces.get(k)!;
}
function refreshService(ws: Row) {
  const fresh = service(ws.customer_id, ws.product_type);
  const old = ws.service_product;
  if (old.tech_support_source === "task" && fresh.source_task_count) {
    ws.tech_support = fresh.tech_support;
  }
  else {
    fresh.tech_support = ws.tech_support || (ws.registered ? "" : fresh.tech_support);
    fresh.tech_support_source = fresh.tech_support ? "manual" : "missing";
  }
  fresh.ops_support = ws.ops_support || (ws.registered ? "" : fresh.ops_support);
  fresh.ops_support_source = fresh.ops_support ? "manual" : "missing";
  ws.service_product = fresh;
}
function workspaceFor(ws: Row, me: Me) {
  refreshService(ws);
  return {
    ...clone(ws),
    customer_name: tags.find(t => t.id === ws.customer_id)?.name ?? ws.customer_name,
    can_manage_versions: me.role === "admin" || me.username === "huyaomin",
    can_manage_licenses: true,
    can_delete: me.role === "admin"
  };
}
function missing(ws: Row): Row[] {
  const out: Row[] = [];
  if (!ws.ops_support) {
    out.push({
      code: "ops_support", label: "缺运维负责人", section: "people"
    });
  }
  if (!ws.env_address) {
    out.push({
      code: "documents", label: "缺文档", section: "documents"
    });
  }
  return out;
}
function summary(ws: Row): Row {
  const instances = ws.instances.map((i: Row) => {
    const mi = !i.archived && ws.product_type === "数开平台" && !i.current_version ? [{
      code: "version", label: "缺版本", section: "version", instance_id: i.id
    }] : [];
    return {
      id: i.id,
      business_line: i.business_line,
      environment_type: i.environment_type,
      name: i.name,
      primary: i.is_primary,
      version: i.current_version,
      version_status: i.current_version && !i.version_confirmed ? "pending" : i.current_version ? "confirmed" : "missing",
      ...(i.bi_version ? { bi_version: i.bi_version } : {}),
      license: i.license ?? emptyLicense(),
      archived: i.archived,
      documents: i.documents ?? [],
      missing_items: mi,
      updated_at: i.updated_at,
      updated_by: i.updated_by
    };
  });
  return {
    id: ws.customer_env_id,
    customer_id: ws.customer_id,
    customer_name: ws.customer_name,
    product_type: ws.product_type,
    env_address: ws.env_address,
    documents: ws.documents,
    tech_support: ws.tech_support,
    ops_support: ws.ops_support,
    deploy_owner: ws.deploy_owner,
    deploy_info: "",
    remark: ws.remark,
    created_at: ws.created_at,
    updated_at: ws.updated_at,
    workspace: {
      instances, missing_items: missing(ws), registered: ws.registered
    }, service_product: ws.service_product
  };
}
function rows(me: Me, q: URLSearchParams): Row[] {
  return tags.map(t => {
    const all = [getWorkspace(t.id, "数开平台"), getWorkspace(t.id, "有数BI")];
    all.forEach(refreshService);
    const relevant = all.filter(w => w.registered || w.service_product.source_task_count);
    const products = relevant.filter(w => !q.get("product_type") || w.product_type === q.get("product_type"));
    const predicate = (w: Row) => {
      const active = w.instances.filter((i: Row) => !i.archived);
      const records = active.map((i: Row) => i.license?.record).filter(Boolean);
      const licenseStatus = q.get("license_status");
      const quick = q.get("quick_view");
      if (q.get("service_status") && w.service_product.state !== q.get("service_status")) {
        return false;
      }
      if (q.get("environment_type") && !active.some((i: Row) => i.environment_type === q.get("environment_type"))) {
        return false;
      }
      const licenseMatch = licenseStatus === "registered" ? records.length > 0
        : licenseStatus === "unregistered" ? active.some((i: Row) => !i.license?.record) || !w.registered
          : records.some((record: Row) => record.status === licenseStatus);
      if (licenseStatus && !licenseMatch) {
        return false;
      }
      const owners = [w.tech_support, w.ops_support, w.service_product.tech_support, w.service_product.ops_support];
      if (quick === "mine" && !owners.includes(me.name)) {
        return false;
      }
      const missingVersion = active.some((i: Row) => w.product_type === "数开平台" && !i.current_version);
      if (quick === "missing" && (!w.registered || (!missing(w).length && !missingVersion))) {
        return false;
      }
      const pending = active.some((i: Row) =>
        (w.product_type === "数开平台" && i.current_version && !i.version_confirmed) || i.bi_version?.status === "pending"
      );
      if (quick === "pending" && !pending) {
        return false;
      }
      if (quick === "unregistered" && w.registered) {
        return false;
      }
      return true;
    };
    const candidates = q.get("quick_view") === "unregistered"
      ? all.filter(w => !q.get("product_type") || w.product_type === q.get("product_type"))
      : products;
    const filtered = candidates.filter(predicate);
    const hasFilter = ["product_type", "quick_view", "service_status", "license_status", "environment_type"]
      .some(name => q.get(name));
    if (!match(t.name, q.get("customer_name")) || (hasFilter && !filtered.length)) {
      return null;
    }
    const registered = relevant.filter(w => w.registered);
    return {
      customer_id: t.id,
      customer_name: t.name,
      product_types: relevant.map(w => w.product_type).join(","),
      detail_count: registered.length,
      maintained_count: registered.length,
      updated_at: registered[0]?.updated_at ?? zero,
      details: registered.map(summary),
      service_products: relevant.map(w => w.service_product)
    };
  }).filter(x => x !== null);
}
function saveWorkspace(data: Row, me: Me): Row {
  const requestKey = String(data.request_key ?? "");
  const requestId = `${data.customer_id}:${data.product_type}:${requestKey}`;
  if (requestKey && requestResults.has(requestId)) {
    return clone(requestResults.get(requestId)!);
  }
  const ws = getWorkspace(Number(data.customer_id), String(data.product_type));
  if (data.revision !== ws.revision) {
    throw new MockHttpError(409, "资料已被别人修改，请合进最新资料后再保存");
  }
  const timestamp = now();
  const oldRemark = ws.remark;
  for (const field of [
    "env_address", "documents", "tech_support", "ops_support", "deploy_owner", "remark"
  ])
    if (field in data) {
      ws[field] = clone(data[field]);
    }
  if (oldRemark !== ws.remark) {
    remarks.unshift({
      id: next(),
      customer_env_id: ws.customer_env_id || 0,
      customer_id: ws.customer_id,
      product_type: ws.product_type,
      before: oldRemark,
      after: ws.remark,
      operator_id: people.findIndex(p => p[1] === me.username) + 1,
      operator_name: me.name,
      recorded_at: timestamp
    });
  }
  const oldInstances: Row[] = ws.instances;
  let primarySeen = false;
  ws.instances = (Array.isArray(data.instances) ? data.instances : oldInstances).filter((i: Row) => !i.remove).map((draft: Row) => {
    const old: Row = oldInstances.find(i => i.id && i.id === draft.id)
      ?? oldInstances.find(i => i.client_key === draft.client_key)
      ?? blankInstance(draft.environment_type);
    const id = old.id || next();
    const version = String(draft.current_version || versions.find(v => v.id === draft.current_version_id)?.version || "");
    const changed = old.current_version !== version || old.current_version_id !== Number(draft.current_version_id || 0);
    const i: Row = {
      ...old,
      ...draft,
      id,
      client_key: `instance:${id}`,
      current_version: version,
      current_version_id: Number(draft.current_version_id || 0),
      version_registered: !!version,
      version_confirmed: changed || draft.confirm_version ? true : !!old.version_confirmed,
      version_source: version ? "ledger" : "unknown",
      version_source_title: version ? "版本台账" : "",
      created_at: old.id ? old.created_at : timestamp,
      created_by: old.id ? old.created_by : me.name,
      updated_at: timestamp,
      updated_by: me.name,
      revision: Number(old.revision || 0) + 1
    };
    delete i.remove;
    delete i.confirm_version;
    delete i.license_selection;
    if (i.is_primary && !i.archived && !primarySeen) {
      primarySeen = true;
    }
    else {
      i.is_primary = false;
    }
    if (changed && ws.product_type === "数开平台") {
      versionEvents.unshift({
        id: next(),
        request_key: requestKey,
        instance_id: id,
        customer_id: ws.customer_id,
        customer_name: ws.customer_name,
        environment: i.name,
        environment_name: i.name,
        kind: old.current_version ? "change" : "initial",
        result: "success",
        from_version_id: old.current_version_id || 0,
        to_version_id: i.current_version_id,
        from_version: old.current_version || "",
        to_version: version,
        effective_at: timestamp,
        recorded_at: timestamp,
        operator_id: people.findIndex(p => p[1] === me.username) + 1,
        operator: me.name,
        task_id: 0,
        note: "客户环境资料登记",
        affects_current: true
      });
    }
    if (!old.id && i.license?.record) {
      i.license.record.instance_id = id;
      for (const event of licenseEvents)
        if (event.customer_id === ws.customer_id && event.product_type === ws.product_type
          && event.instance_id === 0 && event.to_record_id === i.license.record.id) {
          event.instance_id = id;
        }
    }
    if (draft.license_selection) {
      const record = licenses.find(l => l.id === Number(draft.license_selection.record_id)
        && l.customer_id === ws.customer_id && l.product_type === ws.product_type);
      const previous = old.license?.record;
      if (draft.license_selection.record_id && !record) {
        throw new MockHttpError(400, "License 不存在");
      }
      i.license = record ? {
        record,
        confirmed: !!draft.license_selection.confirmed,
        confirmed_at: timestamp,
        confirmed_by: me.name,
        revision: Number(old.license?.revision || 0) + 1
      } : emptyLicense();
      if (record) {
        record.instance_id = id;
        record.environment_type = i.environment_type;
      }
      if (previous?.id !== record?.id) {
        licenseEvents.unshift({
          id: next(),
          customer_id: ws.customer_id,
          product_type: ws.product_type,
          instance_id: id,
          from_record_id: previous?.id ?? 0,
          to_record_id: record?.id ?? 0,
          from_license_number: previous?.license_number ?? "",
          to_license_number: record?.license_number ?? "",
          action: "select",
          operator: me.name,
          recorded_at: timestamp,
          note: ""
        });
      }
    }
    return i;
  });
  ws.registered = true;
  ws.customer_env_id ||= next();
  ws.revision = `revision-${next()}`;
  ws.created_at = ws.created_at === zero ? timestamp : ws.created_at;
  ws.updated_at = timestamp;
  ws.service_product.tech_support = ws.tech_support;
  ws.service_product.ops_support = ws.ops_support;
  const result = workspaceFor(ws, me);
  if (requestKey) {
    requestResults.set(requestId, clone(result));
  }
  return result;
}
function handleTasks(path: string, query: URLSearchParams, method: string, data: Row, me: Me): unknown {
  const d = data;
  const isGet = method === "GET";
  if (path === "auth/me" && isGet) {
    return ok({
      id: people.findIndex(p => p[1] === me.username) + 1,
      name: me.name,
      email: me.email,
      role: me.role === "admin" ? "super_admin" : me.username === "huyaomin" ? "ops_admin" : "normal_user",
      org_group: "技术支持组",
      status: "approved"
    });
  }
  if (path === "users" && isGet) {
    return ok({
      items: people.map(([name, username], i) => ({
        id: i + 1,
        name,
        email: `${username}@example.com`,
        org_group: username === "huyaomin" || username === "lintao" ? "运维组" : "技术支持组",
        role: username === "lisi" ? "super_admin" : username === "huyaomin" ? "ops_admin" : "normal_user",
        status: "approved"
      }))
    });
  }
  if (path === "ops/tasks" && isGet) {
    const found = tasks.filter(t => {
      const scope = query.get("scope");
      const inScope = scope === "mine" ? t.executor === me.name || t.assignee === me.name || t.created_by === me.name
        : scope === "claim" ? t.status === "published" && !t.assignee && !t.executor : true;
      return inScope && (!query.get("status") || t.status === query.get("status"))
        && (!query.get("category") || t.category === query.get("category"))
        && match(t.customer_name, query.get("customer_name")) && match(t.product_type, query.get("product_type"))
        && match(t.title, query.get("keyword"));
    });
    return ok(page(found, query));
  }
  if (path === "ops/tasks" && method === "POST") {
    const roles = String(d.task_role || "技术支持").split(",");
    const assignees = d.role_assignees || {};
    const items = roles.map(role => {
      const owner = roles.length > 1 ? String(assignees[role] || "") : String(d.executor || d.assignee || "");
      const id = next();
      const t: Row = {
        edit_version: `task-${next()}`,
        id,
        publish_batch_id: `batch-${id}`,
        title: "",
        description: "",
        category: "customer_service",
        product_type: "",
        task_role: role,
        customer_name: "",
        customer_stage: "非售前",
        actual_amount: 0,
        shared_months: 0,
        score: 0,
        project_name: "",
        project_no: "",
        due_at: null,
        ...d,
        executor: owner,
        assignee: owner,
        status: "published",
        workflow_instance_id: 0,
        created_by_id: people.findIndex(p => p[1] === me.username) + 1,
        created_by: me.name,
        audit_comment: "",
        created_at: now(),
        updated_at: now()
      };
      t.task_role = role;
      delete t.role_assignees;
      tasks.unshift(t as typeof tasks[number]);
      taskLogs.unshift({
        id: next(), task_id: id, action: "create", operator: me.name, note: "", created_at: now()
      });
      return t;
    });
    return ok({ ...items[0], items });
  }
  const tm = path.match(/^ops\/tasks\/(\d+)(?:\/(logs|claim|transfer|complete|block|unblock))?$/);
  if (tm) {
    const t = tasks.find(x => x.id === Number(tm[1]));
    if (!t) {
      throw new MockHttpError(404, "task not found");
    }
    const action = tm[2];
    if (!action && isGet) {
      return ok(clone(t));
    }
    if (action === "logs" && isGet) {
      return ok(taskLogs.filter(l => l.task_id === t.id));
    }
    if (!action && method === "DELETE") {
      tasks = tasks.filter(x => x.id !== t.id);
      taskLogs.unshift({
        id: next(), task_id: t.id, action: "delete", operator: me.name, note: "", created_at: now()
      });
      return ok("ok");
    }
    if (!action && method === "PUT") {
      if (d.edit_version !== t.edit_version) {
        throw new MockHttpError(409, "任务已被修改，请刷新后再试");
      }
      Object.assign(t, d, {
        id: t.id, edit_version: `task-${next()}`, updated_at: now()
      });
      taskLogs.unshift({
        id: next(), task_id: t.id, action: "update", operator: me.name, note: "", created_at: now()
      });
      return ok(clone(t));
    }
    if ((method === "PUT" && ["claim", "transfer", "complete"].includes(action || ""))
      || (method === "POST" && ["block", "unblock"].includes(action || ""))) {
      let note = "";
      if (action === "claim") {
        if (t.status !== "published" || ((t.assignee || t.executor) && (t.assignee || t.executor) !== me.name
          && me.role !== "admin" && me.username !== "huyaomin")) {
          throw new MockHttpError(400, "task already claimed");
        }
        t.assignee = t.executor = me.name;
        t.status = "in_progress";
      }
      if (action === "transfer") {
        if (t.status === "completed") {
          throw new MockHttpError(400, "invalid task status transition");
        }
        note = String(d.executor || "");
        if (!note) {
          throw new MockHttpError(400, "invalid task payload");
        }
        t.assignee = t.executor = note;
        if (t.status === "published") {
          t.status = "in_progress";
        }
      }
      if (action === "complete") {
        if (t.status !== "in_progress" || t.category !== "value_added") {
          throw new MockHttpError(400, "invalid task status transition");
        }
        note = String(d.submit_note || "");
        if (!note.trim()) {
          throw new MockHttpError(400, "audit comment required");
        }
        t.status = "completed";
        t.audit_comment = note;
        t.completed_at = d.completed_at || now();
      }
      if (action === "block") {
        if (!["in_progress", "published"].includes(t.status)) {
          throw new MockHttpError(400, "invalid task status transition");
        }
        note = String(d.reason || "");
        if (!note.trim()) {
          throw new MockHttpError(400, "audit comment required");
        }
        t.status = "blocked";
      }
      if (action === "unblock") {
        if (t.status !== "blocked") {
          throw new MockHttpError(400, "invalid task status transition");
        }
        t.status = "in_progress";
      }
      t.updated_at = now();
      t.edit_version = `task-${next()}`;
      taskLogs.unshift({
        id: next(), task_id: t.id, action, operator: me.name, note, created_at: now()
      });
      return ok("ok");
    }
  }
  throw new MockHttpError(404, "Not Found");
}
function handleWorkspace(path: string, query: URLSearchParams, method: string, data: Row, me: Me): unknown {
  const d = data;
  const isGet = method === "GET";
  if (path === "customer-envs/customers" && isGet) {
    return ok(page(rows(me, query), query));
  }
  if (path === "customer-envs/workspace" && isGet) {
    return ok(workspaceFor(getWorkspace(Number(query.get("customer_id")), String(query.get("product_type"))), me));
  }
  if (path === "customer-envs/workspace" && method === "PUT") {
    return ok(saveWorkspace(d, me));
  }
  const dm = path.match(/^customer-envs\/(\d+)$/);
  if (dm && method === "DELETE") {
    const ws = [...workspaces.values()].find(w => w.customer_env_id === Number(dm[1]) && w.registered);
    if (!ws) {
      throw new MockHttpError(404, "Not Found");
    }
    workspaces.set(key(ws.customer_id, ws.product_type), makeWorkspace(ws.customer_id, ws.product_type, false));
    return ok("ok");
  }
  if (path === "customer-envs/remark-history" && isGet) {
    return ok(page(remarks.filter(r =>
      r.customer_id === Number(query.get("customer_id")) && r.product_type === query.get("product_type")
    ), query));
  }
  if (path === "ops/ed-versions/history" && isGet) {
    return ok(page(versionEvents.filter(e => e.instance_id === Number(query.get("instance_id"))), query));
  }
  throw new MockHttpError(404, "Not Found");
}
function handleLicenses(path: string, query: URLSearchParams, method: string, data: Row, me: Me): unknown {
  const d = data;
  const isGet = method === "GET";
  if (path === "customer-env-licenses" && isGet) {
    const items = licenses.filter(l => l.customer_id === Number(query.get("customer_id"))
      && l.product_type === query.get("product_type")
      && (query.get("instance_id") ? l.instance_id === Number(query.get("instance_id"))
        : !query.get("environment_type") || l.environment_type === query.get("environment_type"))
      && (match(l.license_number, query.get("q")) || match(l.project_name, query.get("q"))));
    const p = page(items, query);
    return ok({
      ...p, page: Number(query.get("page")) || 1, page_size: Number(query.get("page_size")) || 20
    });
  }
  if (path === "customer-env-licenses/history" && isGet) {
    return ok({
      items: licenseEvents.filter(e => e.customer_id === Number(query.get("customer_id"))
        && e.product_type === query.get("product_type") && e.instance_id === Number(query.get("instance_id")))
    });
  }
  if (path === "customer-env-licenses/parse" && method === "POST") {
    if (!String(d.content || "").startsWith("-----BEGIN PGP MESSAGE-----")) {
      throw new MockHttpError(400, "请粘贴完整的 license 原文（-----BEGIN PGP MESSAGE----- 开头）");
    }
    return ok({
      license_number: "DEMO-LIC-PARSED",
      customer_name: "示例星河制造",
      project_name: "示例星河制造示例项目",
      environment: "生产环境",
      fpm_number: "",
      machine_ids: "示例节点",
      node_size: "2",
      effective_days: "365",
      start_time: day(-1),
      expire_date: day(364),
      apply_type: "示例",
      apply_time: now(),
      owner: me.name,
      notes: "虚构解析结果",
      modules: [{
        module: "EasyDev", start_time: day(-1), effective_days: "365", auth_spec: "示例"
      }]
    });
  }
  if (path === "customer-env-licenses/import/manual" && method === "POST") {
    if (!String(d.content || "").startsWith("-----BEGIN PGP MESSAGE-----")) {
      throw new MockHttpError(400, "请粘贴完整的 license 原文（-----BEGIN PGP MESSAGE----- 开头）");
    }
    const ws = getWorkspace(Number(d.customer_id), String(d.product_type));
    const instance = ws.instances.find((i: Row) => i.id === Number(d.instance_id) && i.id > 0)
      ?? ws.instances.find((i: Row) => !i.id && i.environment_type === d.environment_type);
    if (!instance) {
      throw new MockHttpError(404, "Not Found");
    }
    const previous = instance.license?.record;
    const template: LicenseSeed = {
      customer: ws.customer_id,
      product: ws.product_type,
      status: "valid",
      starts: -1,
      ends: 364,
      project: projects.find(p => p.simple_name === ws.customer_name)?.project_name ?? ws.customer_name,
      nodes: 2,
      modules: [ws.product_type === "数开平台" ? "EasyDev" : "有数BI"],
      imported: 0,
      operator: me.name,
    };
    const rec = makeLicense(ws.customer_id, ws.product_type, instance, template);
    rec.imported_by = me.name;
    licenses.unshift(rec);
    instance.license = {
      record: rec, confirmed: true, confirmed_at: now(), confirmed_by: me.name, revision: Number(instance.license?.revision || 0) + 1
    };
    ws.revision = `revision-${next()}`;
    ws.updated_at = now();
    licenseEvents.unshift({
      id: next(),
      customer_id: ws.customer_id,
      product_type: ws.product_type,
      instance_id: instance.id,
      from_record_id: previous?.id ?? 0,
      to_record_id: rec.id,
      from_license_number: previous?.license_number ?? "",
      to_license_number: rec.license_number,
      action: "import",
      operator: me.name,
      recorded_at: now(),
      note: String(d.file_name || "")
    });
    return ok(clone(rec));
  }
  throw new MockHttpError(404, "Not Found");
}
function handleCustomersAndProjects(path: string, query: URLSearchParams, method: string, data: Row, me: Me): unknown {
  const d = data;
  const isGet = method === "GET";
  if (path === "customers/tags" && isGet) {
    return ok(clone(tags));
  }
  if (path === "customers/tags" && method === "POST") {
    if (tags.some(t => t.name === String(d.name).trim())) {
      throw new MockHttpError(400, "客户名称已存在");
    }
    const tag = {
      id: next(),
      name: String(d.name || "").trim(),
      group: String(d.group || ""),
      description: String(d.description || ""),
      created_at: now()
    };
    tags.unshift(tag);
    return ok(clone(tag));
  }
  const tagMatch = path.match(/^customers\/tags\/(\d+)$/);
  if (tagMatch && (method === "PUT" || method === "DELETE")) {
    const tag = tags.find(t => t.id === Number(tagMatch[1]));
    if (!tag) {
      throw new MockHttpError(404, "Not Found");
    }
    if (method === "DELETE") {
      tags = tags.filter(t => t !== tag);
      return ok("ok");
    }
    if (tags.some(t => t !== tag && t.name === String(d.name).trim())) {
      throw new MockHttpError(400, "客户名称已存在");
    }
    Object.assign(tag, {
      name: String(d.name || "").trim(), group: String(d.group || ""), description: String(d.description || "")
    });
    return ok(clone(tag));
  }
  if (path === "customers/project-tags-related" && isGet) {
    return ok(page(projects.filter(p => match(p.simple_name, query.get("customer_name"))), query));
  }
  if (path === "customers/project-tags-related" && method === "POST") {
    const p = {
      ...d, id: next(), source_id: null, create_time: now()
    };
    projects.unshift(p as typeof projects[number]);
    return ok(clone(p));
  }
  const pm = path.match(/^customers\/project-tags-related\/(\d+)$/);
  if (pm && method === "PUT") {
    const p = projects.find(x => x.id === Number(pm[1]));
    if (!p) {
      throw new MockHttpError(404, "Not Found");
    }
    Object.assign(p, d, { id: p.id });
    return ok(clone(p));
  }
  if (path === "customers/maintenance-dynamics/codes" && isGet) {
    if (me.role !== "admin") {
      throw new MockHttpError(403, "forbidden");
    }
    return ok([...[
      "有数BI", "知数", "指标平台", "ChatBI", "数开平台", "NDH", "实时计算", "数据服务", "标签画像"
    ].map(code_name => ({ code_type: "1003", code_name })),
    ...["验收完成", "服务到期", "双方确认"].map(code_name => ({ code_type: "1004", code_name }))]);
  }
  throw new MockHttpError(404, "Not Found");
}
// 工单页「EP 历史」的虚构 EP 工单
const EP_ISSUES: [string, string, string[], number][] = [
  ["Task-25481", "【示例星河制造】有数BI 仪表板导出 PDF 后图表空白", ["有数BI", "导出", "仪表板"], 3],
  ["Task-25417", "【示例云杉物流】数开平台离线任务调度延迟 30 分钟以上", ["数开平台", "调度", "性能"], 6],
  ["Task-25390", "【示例青岚科技】有数BI 行级权限配置后部分用户看不到数据", ["有数BI", "权限", "行级权限"], 9],
  ["Task-25302", "【示例远帆能源】数据权限申请审批后中文名显示为空", ["数开平台", "权限申请", "用户"], 14],
  ["Task-25288", "【示例山川零售】API 发布报错：数据源连接超时", ["数据服务", "API 发布", "数据源"], 17],
  ["Task-25233", "【示例星河制造】实时计算任务重启后 Kafka 位点回退", ["实时计算", "Kafka", "位点"], 21],
  ["Task-25196", "【示例云杉物流】有数BI 邮件订阅没有按时发送", ["有数BI", "订阅", "邮件"], 26],
  ["Task-25140", "【示例青岚科技】数开平台升级后 Hive 表元数据同步失败", ["数开平台", "元数据", "升级"], 33],
  ["Task-25077", "【示例远帆能源】权限申请单一直停在待审批", ["数开平台", "权限申请", "审批流"], 40],
  ["Task-24988", "【示例山川零售】有数BI 数据集刷新报错 OOM", ["有数BI", "数据集", "内存"], 48],
  ["Task-24931", "【示例星河制造】指标平台口径修改后历史数据没有重算", ["指标平台", "口径", "回刷"], 55],
  ["Task-24870", "【示例云杉物流】API 发布后调用返回 403", ["数据服务", "API 发布", "鉴权"], 63],
  ["Task-24802", "【示例青岚科技】有数BI 大屏在 4K 屏幕上字体模糊", ["有数BI", "大屏", "显示"], 71],
  ["Task-24755", "【示例远帆能源】数开平台 License 到期提醒没有发出", ["数开平台", "License", "通知"], 80],
];
function handleIssues(path: string, method: string, data: Row): unknown {
  if (method !== "POST") throw new MockHttpError(404, "Not Found");
  if (path === "issues/search-feedback") return ok({ ok: true });
  const q = String(data.query ?? "").trim();
  if (!q) throw new MockHttpError(400, "query is required");
  const words = q.toLowerCase().split(/[\s,，、/]+/).filter(Boolean);
  const hits = EP_ISSUES.map(([id, name, tags, ago]) => {
    const text = `${name} ${tags.join(" ")}`.toLowerCase();
    const idHit = words.some((w) => id.toLowerCase().includes(w.replace(/^task-?/, "")) && /\d{3,}/.test(w));
    // 中文没有空格：整句没命中时，按两个字一段再找
    let matched = words.filter((w) => text.includes(w));
    if (!matched.length && !idHit) {
      const grams = new Set<string>();
      for (const w of words) for (let i = 0; i + 2 <= w.length; i++) grams.add(w.slice(i, i + 2));
      matched = [...grams].filter((g) => text.includes(g));
      if (matched.length < 2) matched = [];
    }
    if (!idHit && !matched.length) return null;
    const score = idHit ? 0.98 : Math.min(0.95, 0.42 + matched.length * 0.11);
    return {
      issue_id: id, issue_name: name, issue_url: `https://ep.example.com/issue/${id}`, score, es_score: score * 30,
      matched_fields: ["issue_name"], matched_keywords: idHit ? [] : matched.slice(0, 8), tags,
      reason: idHit ? "工单号匹配" : `命中关键词：${matched.slice(0, 4).join("、")}`,
      source_updated_time: day(-ago).slice(0, 19).replace("T", " "), indexed_at: now(),
    };
  }).filter((x): x is NonNullable<typeof x> => !!x).sort((a, b) => b.score - a.score);
  const size = Number(data.size) || 20, offset = Number(data.offset) || 0;
  return ok({
    request_id: `demo-${Date.now()}`, query: q, total: hits.length, rank_window_limited: false, rank_window_total: hits.length,
    took_ms: 12, items: hits.slice(offset, offset + size),
  });
}
// 内部导航的虚构入口：[分类, 名称, 网址, 用途, 类型]
const NAV_SEEDS: [string, string, string, string, string][] = [
  ["DEMO环境", "有数BI 演示环境", "https://bi-demo.example.com", "给客户演示报表、大屏和自助分析，账号找售前要", "demo"],
  ["DEMO环境", "数开平台演示环境", "https://dev-demo.example.com", "演示离线开发、调度、数据地图", "demo"],
  ["DEMO环境", "指标平台演示环境", "https://metric-demo.example.com", "演示指标定义、口径管理和指标看板", "demo"],
  ["FAQ平台", "售后 FAQ", "https://faq.example.com", "常见问题的标准答复，回客户前先搜一下", "knowledge"],
  ["FAQ平台", "产品手册", "https://docs.example.com/manual", "各产品各版本的用户手册和部署手册", "knowledge"],
  ["工单系统", "EP 工单", "https://ep.example.com", "提研发工单、看处理进度", "system"],
  ["工单系统", "客户反馈表", "https://form.example.com/feedback", "客户的需求和建议先登记在这里", "form"],
  ["售后部门文档", "值班手册", "https://wiki.example.com/duty", "值班要看的群、要回的告警、升级流程", "document"],
  ["售后部门文档", "版本发布记录", "https://wiki.example.com/release", "每个版本修了什么、有哪些已知问题", "document"],
  ["新员工入职指引", "新人第一周", "https://wiki.example.com/onboarding", "账号开通、环境准备、要读的资料", "document"],
  ["AI智能体", "日志分析助手", "https://agent.example.com/log", "贴一段报错日志，帮你找可能的原因", "tool"],
];
const navLinks: Row[] = NAV_SEEDS.map(([category, name, url, description, resource_type], i) => ({
  id: i + 1, name, url, category, description, resource_type, is_active: true,
  order: NAV_SEEDS.slice(0, i).filter((x) => x[0] === category).length + 1,
  created_at: day(-90), updated_at: day(-30), updated_by: "admin@example.com",
}));
navLinks.push({ id: 99, name: "旧版知识库", url: "https://old-kb.example.com", category: "FAQ平台", description: "已迁到售后 FAQ，留着查老资料", resource_type: "knowledge", is_active: false, order: 9, created_at: day(-400), updated_at: day(-60), updated_by: "admin@example.com" });
const navFavs = new Set<number>([4, 8]);
const navSorted = () => [...navLinks].sort((a, b) => String(a.category).localeCompare(String(b.category), "zh-CN") || a.order - b.order || a.id - b.id);
function handleNav(path: string, method: string, data: Row, me: Me, raw: unknown): unknown {
  const isGet = method === "GET";
  if (path === "nav-links" && isGet) return ok(clone(navSorted().filter((l) => l.is_active)));
  if (path === "nav-links/favorites" && isGet) return ok([...navFavs]);
  const fm = path.match(/^nav-links\/(\d+)\/favorite$/);
  if (fm) {
    if (method === "PUT") navFavs.add(Number(fm[1]));
    else navFavs.delete(Number(fm[1]));
    return ok({ ok: true });
  }
  if (!path.startsWith("admin/")) throw new MockHttpError(404, "Not Found");
  if (me.role !== "admin") throw new MockHttpError(403, "forbidden");
  if (path === "admin/nav-links" && isGet) return ok(clone(navSorted()));
  if (path === "admin/nav-links" && method === "POST") {
    const l = { ...data, id: next(), order: navLinks.filter((x) => x.category === data.category).length + 1, created_at: now(), updated_at: now(), updated_by: me.email };
    navLinks.push(l);
    return ok(clone(l));
  }
  if (path === "admin/nav-links/reorder") {
    for (const it of (data.items as Row[]) ?? []) {
      const l = navLinks.find((x) => x.id === it.id);
      if (l) l.order = it.order;
    }
    return ok("ok");
  }
  const m = path.match(/^admin\/nav-links\/(\d+)(\/preview)?$/);
  const l = m && navLinks.find((x) => x.id === Number(m[1]));
  if (!m || !l) throw new MockHttpError(404, "not found");
  if (m[2] && method === "POST") {
    // 演示里截图不上传，直接用浏览器里的临时地址显示
    const f = raw instanceof FormData ? raw.get("file") : null;
    if (f instanceof Blob) l.preview_url = URL.createObjectURL(f);
    return ok(clone(l));
  }
  if (m[2] && method === "DELETE") {
    delete l.preview_url;
    return ok({ ok: true });
  }
  if (method === "PUT") {
    if (data.url !== l.url) delete l.preview_url;
    Object.assign(l, data, { updated_at: now(), updated_by: me.email });
    return ok(clone(l));
  }
  if (method === "DELETE") {
    navLinks.splice(navLinks.indexOf(l), 1);
    navFavs.delete(l.id);
    return ok("ok");
  }
  throw new MockHttpError(404, "Not Found");
}
export function handlePortal(path: string, query: URLSearchParams, method: string, data: Record<string, unknown>, me: Me, raw?: unknown): unknown {
  if (path.startsWith("issues/")) {
    return handleIssues(path, method, data);
  }
  if (path.startsWith("nav-links") || path.startsWith("admin/nav-links")) {
    return handleNav(path, method, data, me, raw);
  }
  if (path.startsWith("duty/") || path.startsWith("admin/duty/")) {
    const list = people.map(([name, username], i) => ({ id: i + 1, name, org_group: username === "huyaomin" || username === "lintao" ? "运维组" : "技术支持组" }));
    return handleDuty(path, query, method, data, list, list.find((u) => u.name === me.name) ?? list[0]);
  }
  if (path.startsWith("ops/changes") || path === "ops/change-schedule") {
    return handleChanges(path, query, method, data, { name: me.name, role: me.role === "admin" ? "super_admin" : me.username === "huyaomin" ? "ops_admin" : "normal_user" });
  }
  if (path.startsWith("ops/ed-dashboard")) return handleDashboard(path, query, method);
  if (path.startsWith("ops/ed-versions")) {
    const id = people.findIndex((p) => p[1] === me.username) + 1;
    const edMe = { id, name: me.name, role: me.role === "admin" ? "super_admin" : me.username === "huyaomin" ? "ops_admin" : "normal_user", org_group: "技术支持组" };
    const handled = handleVersions(path, query, method, data, edMe);
    if (handled !== undefined) return handled;
  }
  if (path.startsWith("ops/work-task") || path.startsWith("ops/governance") || path.startsWith("ops/team-board") || path.startsWith("ops/ed-incidents") || path.startsWith("ops/ed-retrospectives") || path === "customer-envs/remark") {
    const id = people.findIndex((p) => p[1] === me.username) + 1;
    const edMe = { id, name: me.name, role: me.role === "admin" ? "super_admin" : me.username === "huyaomin" ? "ops_admin" : "normal_user", org_group: "技术支持组" };
    if (path.startsWith("ops/ed-incidents") || path.startsWith("ops/ed-retrospectives")) return handleIncidents(path, query, method, data, edMe);
    if (path.startsWith("ops/work-task-stats/")) return handleTeamStats(path, query, method);
    if (path.startsWith("ops/governance") || path === "ops/work-tasks/block-history") return handleGovernance(path, query, method, data, edMe);
    return path.startsWith("ops/team-board") ? handleBoard(path, query, method, data, edMe) : handleEdTasks(path, query, method, data, edMe);
  }
  if (path === "auth/me" || path === "users" || path.startsWith("ops/tasks")) {
    return handleTasks(path, query, method, data, me);
  }
  if (path.startsWith("customer-env-licenses")) {
    return handleLicenses(path, query, method, data, me);
  }
  if (path.startsWith("customer-envs/") || path.startsWith("ops/ed-versions")) {
    return handleWorkspace(path, query, method, data, me);
  }
  if (path.startsWith("customers/")) {
    return handleCustomersAndProjects(path, query, method, data, me);
  }
  throw new MockHttpError(404, "Not Found");
}
