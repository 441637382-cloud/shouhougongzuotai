// 维保到期跟进的接口（后端见 backend/app/renewals/api.py，只给管理员）
import { call, post } from "../../api";

export interface RenewalNote {
  id: string;
  kind: "note" | "change";
  author: string;
  body: string;
  at: string;
}

export interface RenewalFields {
  customer: string;
  product: string;
  expire_on: string | null;
  expire_basis: string;
  fpm: string;
  sales: string;
  support: string;
  stage: string;
  situation: string;
  next_step: string;
  next_on: string | null;
}

export interface RenewalItem extends RenewalFields {
  id: number;
  version: number;
  updated_by: string;
  updated_at: string;
  last_note: RenewalNote | null;
  note_count: number;
}

export interface RenewalList {
  items: RenewalItem[];
  stages: string[];
  today: string;
}

const BASE = "/api/ops/renewals";
export const fetchRenewals = () => call<RenewalList>(BASE);
export const createRenewal = (f: RenewalFields) => post<RenewalItem>(BASE, f);
export const updateRenewal = (id: number, f: RenewalFields, version: number) =>
  call<RenewalItem>(`${BASE}/${id}`, { method: "PUT", body: JSON.stringify({ ...f, version }) });
export const deleteRenewal = (id: number, version: number) =>
  call<void>(`${BASE}/${id}?version=${version}`, { method: "DELETE" });
export const fetchNotes = (id: number) => call<RenewalNote[]>(`${BASE}/${id}/notes`);
/** 加跟进也会让客户的版本号加一，返回新的版本号 */
export const addNote = (id: number, body: string) => post<RenewalNote & { version: number }>(`${BASE}/${id}/notes`, { body });

/** 到今天还有几天（负数是已经过了） */
export const daysFrom = (today: string, d: string) =>
  Math.round((Date.parse(d) - Date.parse(today)) / 86_400_000);

/** 不再需要跟的分类：默认的「要跟进」里不显示 */
export const CLOSED_STAGES = ["已续保", "流失"];
