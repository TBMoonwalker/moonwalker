import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import { createPinia, setActivePinia } from "pinia"
import { nextTick } from "vue"

import { useTradeTableFeed } from "../src/composables/useTradeTableFeed"
import { useWebSocketDataStore } from "../src/stores/websocket"

// Contract (TODOS 2026-11-18 deferral): a non-array WS payload must degrade
// to a stale table, never wipe the last good rows. The backend never
// broadcasts non-arrays and the store refuses to certify freshness for
// invalid payloads, so this is data-side insurance against a feed hiccup.

beforeEach(() => {
  setActivePinia(createPinia())
})

afterEach(() => vi.restoreAllMocks())

function makeFeed() {
  const store = useWebSocketDataStore("qa-trade-feed")
  const normalizeRows = vi.fn((raw: unknown[]) =>
    raw.map((row) => ({ id: String((row as { id?: unknown }).id ?? "") })),
  )
  const feed = useTradeTableFeed({
    websocketId: "qa-trade-feed",
    waitingText: "waiting",
    emptyText: "empty",
    normalizeRows,
  })
  return { store, feed, normalizeRows }
}

describe("useTradeTableFeed · invalid WS payloads keep last good rows", () => {
  it("starts empty before the first frame", () => {
    const { feed } = makeFeed()
    expect(feed.rows.value).toHaveLength(0)
  })

  it("keeps the last normalized rows on unparseable and non-array frames", async () => {
    const { store, feed } = makeFeed()

    store.setRaw(JSON.stringify([{ id: 1 }, { id: 2 }]), true)
    await nextTick()
    expect(feed.rows.value).toHaveLength(2)

    // Unparseable payload: the store normalizes it to data=null.
    store.setRaw("{not-json", false)
    await nextTick()
    expect(feed.rows.value).toHaveLength(2)

    // Parsed but non-array payload.
    store.setRaw(JSON.stringify({ unexpected: true }), false)
    await nextTick()
    expect(feed.rows.value).toHaveLength(2)
  })

  it("demotes freshness on parseable non-array frames so stale rows are not passed off as current", async () => {
    const { store, feed } = makeFeed()

    store.setRaw(JSON.stringify([{ id: 1 }]), true)
    await nextTick()
    expect(store.fresh).toBe(true)
    const generationBefore = store.generation

    // Parseable non-array: the store would keep certifying freshness from
    // the producer flag; the composable demotes it instead, so the stale
    // rows surface under a not-fresh indicator.
    store.setRaw(JSON.stringify({ error: "upstream glitch" }), true)
    await nextTick()
    expect(store.fresh).toBe(false)
    expect(store.generation).toBe(generationBefore + 1)
    expect(feed.rows.value).toHaveLength(1)

    // A good array frame restores certification.
    store.setRaw(JSON.stringify([{ id: 2 }]), true)
    await nextTick()
    expect(store.fresh).toBe(true)
    expect(feed.rows.value).toHaveLength(1)
  })

  it("still replaces rows on every good array frame", async () => {
    const { store, feed } = makeFeed()

    store.setRaw(JSON.stringify([{ id: 1 }]), true)
    await nextTick()
    expect(feed.rows.value).toHaveLength(1)

    store.setRaw(JSON.stringify([{ id: 2 }, { id: 3 }]), true)
    await nextTick()
    expect(feed.rows.value).toHaveLength(2)
    expect(feed.rows.value[1]?.id).toBe("3")
  })

  it("flags retained rows stale on bad frames and clears on the next good frame", async () => {
    const { store, feed } = makeFeed()

    expect(feed.feedStale.value).toBe(false)

    store.setRaw(JSON.stringify([{ id: 1 }]), true)
    await nextTick()
    expect(feed.feedStale.value).toBe(false)

    // Unparseable payload (store normalizes to data=null): rows retained.
    store.setRaw("{not-json", false)
    await nextTick()
    expect(feed.feedStale.value).toBe(true)
    expect(feed.rows.value).toHaveLength(1)

    // Parseable non-array payload: same staleness gate.
    store.setRaw(JSON.stringify({ error: "upstream glitch" }), true)
    await nextTick()
    expect(feed.feedStale.value).toBe(true)

    // A good frame re-certifies and unblocks bulk actions.
    store.setRaw(JSON.stringify([{ id: 2 }]), true)
    await nextTick()
    expect(feed.feedStale.value).toBe(false)
  })

  it("marks the feed stale on store invalidation (disconnect/suspend) with no data change", async () => {
    const { store, feed } = makeFeed()

    store.setRaw(JSON.stringify([{ id: 1 }]), true)
    await nextTick()
    expect(feed.feedStale.value).toBe(false)

    // App.vue's CLOSED handler and the hidden-tab suspend path both call
    // store.invalidate() WITHOUT changing data — the generation watcher
    // must catch what the data watcher cannot.
    store.invalidate()
    await nextTick()
    expect(feed.feedStale.value).toBe(true)
    expect(feed.rows.value).toHaveLength(1)

    // Only a good server frame re-certifies.
    store.setRaw(JSON.stringify([{ id: 2 }]), true)
    await nextTick()
    expect(feed.feedStale.value).toBe(false)
  })

  it("local projections update rows without re-certifying a stale feed", async () => {
    const { store, feed } = makeFeed()

    store.setRaw(JSON.stringify([{ id: 1 }, { id: 2 }]), true)
    await nextTick()
    store.invalidate()
    await nextTick()
    expect(feed.feedStale.value).toBe(true)

    // A client-side post-action projection (single-row resolve) updates
    // the shared data — badges and remounts stay consistent — but does
    // not stamp dataGeneration, so the gate survives it.
    store.setLocalData(JSON.stringify([{ id: 2 }]))
    await nextTick()
    expect(feed.rows.value).toHaveLength(1)
    expect(feed.feedStale.value).toBe(true)

    store.setRaw(JSON.stringify([{ id: 2 }, { id: 3 }]), true)
    await nextTick()
    expect(feed.feedStale.value).toBe(false)
  })

  it("a remounted feed re-derives staleness from store state", async () => {
    const { store } = makeFeed()

    store.setRaw(JSON.stringify([{ id: 1 }]), true)
    await nextTick()

    // The component unmounts (tab switch) and the socket retracts while
    // unmounted — the generation bump is invisible to any watcher.
    store.invalidate()

    // Switching back mounts a fresh composable over the same store: the
    // retained data predates the retraction, so the gate seeds stale.
    const remounted = useTradeTableFeed({
      websocketId: "qa-trade-feed",
      waitingText: "waiting",
      emptyText: "empty",
      normalizeRows: (raw: unknown[]) =>
        raw.map((row) => ({ id: String((row as { id?: unknown }).id ?? "") })),
    })
    expect(remounted.feedStale.value).toBe(true)
    expect(remounted.rows.value).toHaveLength(1)

    // A real server frame re-certifies for everyone.
    store.setRaw(JSON.stringify([{ id: 2 }]), true)
    await nextTick()
    expect(remounted.feedStale.value).toBe(false)
  })
})