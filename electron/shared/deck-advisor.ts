import { recommendDraftBuilds } from './draft-builds'
import { isSealed, recommendSealed, type SealedRecommendation } from './sealed'
import type { DraftState } from './state'

/** A pool has one set of suggestions. OCR updates only affect progress against it. */
export class DeckAdvisor {
  private key = ''
  private result: SealedRecommendation | null = null

  suggestions(state: DraftState): SealedRecommendation | null {
    if (state.phase !== 'complete' || state.model.state !== 'ready' || !state.pool.length) {
      this.key = ''
      this.result = null
      return null
    }
    const sealed = isSealed(state.format, state.eventName)
    const key = JSON.stringify([sealed, state.set, state.model.modelId,
      state.pool.map(c => [c.grpId, c.unresolved, c.setPercentile, c.percentile])])
    if (key !== this.key) {
      this.result = sealed ? recommendSealed(state.pool) : recommendDraftBuilds(state.pool)
      this.key = key
    }
    return this.result
  }
}
