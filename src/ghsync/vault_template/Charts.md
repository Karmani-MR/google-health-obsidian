---
type: dashboard
summary: "Trends from Fitbit data: recovery, sleep and activity, with medical events marked."
cssclasses: [health-view]
tags: [health, charts]
---

# Health Charts

Dashed red lines are entries from Medical Records. Grey bands are stretches when the Fitbit wasn't worn. Every number behind these is in [[Health Data]].

```dataviewjs
await dv.view("__FOLDER__/System/health-view", { mode: "charts" })
```
