/**
 * 校园事务分类与推荐问题（阶段 1 为静态配置，阶段 7 起改为后端下发）。
 * 内容均为真实校园事务类型，不使用虚构统计数据与宣传文案。
 */

export interface AffairsCategory {
  /** 分类标识，与知识库 category 元数据对应 */
  key: string
  title: string
  /** 归口部门，用于展示「该事项由谁负责」 */
  department: string
  description: string
  /** 推荐问题，用于首屏一键提问 */
  examples: string[]
}

/** 依据 2026 年学生手册并经问答接口实测的推荐问题。 */
export const HANDBOOK_QUESTIONS = {
  transferCount: '在校期间有几次转专业机会？',
  transferNotice: '转专业名单的公示期是多少天？',
  scholarshipYear: '申请国家奖学金对年级有什么要求？',
  dormHours: '学生宿舍楼每天几点关门？',
  retake: '必修课补考后仍不及格，是否必须重修？',
  library: '图书馆一次可以借几本书，借期是多少天？',
  fireInspection: '学校的消防安全检查每年至少进行几次？',
  academicStanding: '学生累计多少门非任选课未获得学分会留级？',
} as const

/** 已验证需要两个领域参与，且能从学生手册引用对应条款。 */
export const CROSS_DEPARTMENT_QUESTIONS = {
  retakeScholarship: '必修课补考后仍不及格是否必须重修？申请国家奖学金对年级有什么要求？',
  transferDorm: '在校期间有几次转专业机会？学生宿舍楼每天几点关门？',
} as const

export const AFFAIRS_CATEGORIES: AffairsCategory[] = [
  {
    key: 'academic',
    title: '教务与学籍',
    department: '教务处',
    description: '课程与选课、考试安排、成绩复核、重修与学籍异动',
    examples: [
      HANDBOOK_QUESTIONS.transferCount,
      HANDBOOK_QUESTIONS.transferNotice,
      HANDBOOK_QUESTIONS.retake,
    ],
  },
  {
    key: 'student_affairs',
    title: '奖助与评优',
    department: '学生工作处',
    description: '奖学金评定、助学金与困难认定、勤工助学、评优处分',
    examples: [
      HANDBOOK_QUESTIONS.scholarshipYear,
    ],
  },
  {
    key: 'campus_life',
    title: '宿舍与后勤',
    department: '后勤保障处',
    description: '宿舍入住与调换、报修流程、水电与门禁、校园卡服务',
    examples: [
      HANDBOOK_QUESTIONS.dormHours,
    ],
  },
  {
    key: 'notice',
    title: '通知与办事指南',
    department: '党政办公室',
    description: '校历与放假安排、证明开具、盖章流程、各类办事指南',
    examples: [
      HANDBOOK_QUESTIONS.library,
    ],
  },
  {
    key: 'safety',
    title: '安全与防范',
    department: '保卫处',
    description: '消防与用电安全、治安与防诈骗、交通秩序、信息安全、大型活动安全',
    examples: [
      HANDBOOK_QUESTIONS.fireInspection,
    ],
  },
  {
    key: 'common',
    title: '学生通用制度',
    department: '学生工作部（处）',
    description: '面向全校学生的基础管理制度，教务、学务与后勤场景均适用',
    examples: [
      HANDBOOK_QUESTIONS.academicStanding,
    ],
  },
]
