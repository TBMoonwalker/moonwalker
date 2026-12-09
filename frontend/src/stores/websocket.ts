import { defineStore } from 'pinia'

export type WebSocketStatus = 'CONNECTING' | 'OPEN' | 'CLOSED'

export const useWebSocketDataStore = (wsId: string) => defineStore(`${wsId}`, {
  state: () => {
    return {
      raw: null as string | null,
      data: null as unknown,
      status: 'CONNECTING' as WebSocketStatus,
      hasReceivedData: false,
      lastMessageAt: null as number | null,
      lastStatusAt: null as number | null,
      reconnectCount: 0,
      fresh: false,
      generation: 0,
      // Generation that produced `data`. Stamped by every successfully
      // parsed server frame (setRaw) so a remounting consumer can tell
      // whether retained data predates the last retraction: staleness is
      // `generation !== dataGeneration` once data has been received.
      // Local projections (setLocalData) deliberately do NOT stamp it.
      dataGeneration: 0,
    }
  },
  actions: {
    setRaw(payload: string | null, fresh = false) {
      this.raw = payload
      this.hasReceivedData = true
      this.lastMessageAt = Date.now()
      if (payload === null || payload === undefined) {
        this.data = null
        this.fresh = false
        return
      }
      try {
        this.data = JSON.parse(payload)
        this.dataGeneration = this.generation
        this.fresh = fresh
      } catch {
        this.data = null
        this.fresh = false
      }
    },
    setLocalData(payload: string) {
      // Client-side post-action projection (e.g. after a single-row
      // resolve): updates `data` so badges and remounts stay consistent,
      // WITHOUT certifying the feed — dataGeneration is not stamped, so
      // consumers still see the retraction until a real server frame.
      try {
        this.data = JSON.parse(payload)
      } catch {
        // A malformed local projection is a programming error; keep the
        // last good data rather than blanking the table.
      }
    },
    invalidate() {
      this.fresh = false
      this.generation += 1
    },
    setStatus(status: WebSocketStatus) {
      this.status = status
      this.lastStatusAt = Date.now()
    },
    markReconnect() {
      this.reconnectCount += 1
      this.lastStatusAt = Date.now()
    }
  }
})()
