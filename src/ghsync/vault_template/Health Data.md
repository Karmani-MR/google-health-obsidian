---
type: dashboard
summary: "Every day of Fitbit and phone health data in one spreadsheet; click a column to graph it."
cssclasses: [health-view]
tags: [health]
---

# Health Data

Click a column name to graph it. Click its arrows to sort. Trends are in [[Charts]]; the overview is [[Health]].

```dataviewjs
await dv.view("__FOLDER__/System/health-view", { mode: "table" })
```
