/**
 * 用户反馈原因字典。
 *
 * 为什么集中定义：学生端点踩时提交的 `reason_code` 与
 * 管理端筛选、统计展示必须使用同一套编码，否则管理端按原因筛选会筛不到数据。
 * 后端只约束长度（≤32），不做枚举校验，因此**前端必须保持一致**。
 */

export interface FeedbackReason {
  code: string
  label: string
  /** 管理端筛选时的说明，帮助学生理解该选项含义 */
  hint: string
}

export const FEEDBACK_REASONS: FeedbackReason[] = [
  { code: 'incomplete', label: '信息不全', hint: '回答缺少办理时间、材料或地点等关键信息' },
  { code: 'inaccurate', label: '回答不准确', hint: '回答与原文规定不一致' },
  { code: 'outdated', label: '资料已过期', hint: '引用的资料已被新版本替代' },
  { code: 'irrelevant', label: '答非所问', hint: '没有回答所问的问题' },
  { code: 'source_unclear', label: '来源不清晰', hint: '没有给出可核对的资料出处' },
  { code: 'other', label: '其他原因', hint: '以上都不符合，需要补充说明' },
]

/** 原因码 → 中文标签；未知编码原样返回，避免隐藏数据 */
export function feedbackReasonLabel(code: string | null | undefined): string {
  if (!code) return '—'
  return FEEDBACK_REASONS.find((item) => item.code === code)?.label ?? code
}

/** 管理端点踩统计/筛选用的编码集合 */
export const FEEDBACK_REASON_CODES: string[] = FEEDBACK_REASONS.map((item) => item.code)
