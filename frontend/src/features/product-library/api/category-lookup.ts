import { http } from '@/shared/api/http-client'

export interface CategoryCandidate { id: string; name: string; path: string }
export interface MeasureModule {
  id: string
  prefix: string
  suffix: string
  required: boolean
  requiredTips: string
  placeholder: string
  units: Array<{ label: string; value: string }>
  dataType: 'float' | 'int'
  minimum: number | null
  maximum: number | null
  precision: number | null
  unitRules?: Array<{ unitId: string; minimum: number | null; maximum: number | null }> | null
}
export interface MeasureTemplate { id: string; name: string; modules: MeasureModule[] }
export interface CategoryAttribute {
  id: string
  label: string
  required: boolean
  options: Array<{ label: string; value: string }>
  placeholder?: string
  control: 'single' | 'multi' | 'text' | 'number' | 'measure' | 'multi_measure' | 'unknown'
  allowCustom: boolean | null
  ruleStatus: 'confirmed' | 'unknown'
  maxValues?: number | null
  measureTemplates?: MeasureTemplate[]
  multiMeasureRule?: {
    units: Array<{ label: string; value: string }>
    minimum: number | null
    maximum: number | null
    precision: number | null
    dataType: 'float' | 'int'
  } | null
  pictureRule?: { id: string; label: string; required: boolean; labelTips: string } | null
}
export interface CategoryTreeItem { id: string; name: string; isLeaf: boolean; enabled: boolean; industryStatus?: number | null }
export interface PredictedCategory extends CategoryCandidate {
  levels: Array<{ id: string; name: string }>
  selectable: boolean | null
}

interface PredictionResult {
    status: 'missing_data' | 'no_recommendation' | 'needs_category_confirmation' | 'recommended'
    sourceVersion: string
    missing: string[]
    shopId: string | null
    candidates: PredictedCategory[]
    recommendedId: string | null
}

export async function predictProductCategory(productId: string) {
  return (await http.post<PredictionResult>('/category-lookup/predict', { productId })).data
}

export async function predictManualCategory(title: string, imageUrl: string) {
  return (await http.post<PredictionResult>('/category-lookup/predict/manual', { title, imageUrl })).data
}

export async function fetchCategoryTree(parentId = '0', shopId: string | null = null, refresh = false) {
  return (await http.post<{ shopId: string; parentId: string; items: CategoryTreeItem[]; fromCache: boolean;
    shops: Array<{ id: string; name: string }> }>(
    '/category-lookup/tree', { parentId, shopId, refresh },
  )).data
}

export async function searchCategoryCandidates(keyword: string, shopId: string | null = null) {
  return (await http.post<{ shopId: string; candidates: CategoryCandidate[] }>(
    '/category-lookup/search', { keyword, shopId },
  )).data
}

export async function fetchCategoryAttributes(shopId: string, categoryId: string, title: string, refresh = false) {
  return (await http.post<{ categoryId: string; attributes: CategoryAttribute[] }>(
    '/category-lookup/schema', { shopId, categoryId, title, refresh },
  )).data
}

export async function fetchOriginalCategoryAttributes(categoryId: string, title: string, refresh = false) {
  return (await http.post<{ shopId: string; categoryId: string; attributes: CategoryAttribute[] }>(
    '/category-lookup/schema/auto', { categoryId, title, refresh },
  )).data
}
