# Equipment health watch (kilns + dryers) – design

Intent: help maintenance see wear and coming failures on Four1, Four2 and the dryers before a trip, without any PLC
change (the PLCs measure no motor current; the Ia_M fields exist but are never written).

Approved items (user "ok" to the recommended set 1, 2, 3, 5, 9):
1. Danfoss drive warnings (kilns): status words DB44 cvH.IW600..620 (6 drives: VT_TIRO_1/2, VT_RCP, VT_CTRVEC,
   VT_BOV_IMP, VT_FOSO_IMP). Bits 14 current/torque limit, 15 thermal warning, 7 warning -> alarms while the fan runs.
2. Fan working harder than usual: (a) the fan's controller keeps PID_INC on for 15 min (fan at its limit / blocked duct /
   damper / belt); (b) 30-min average speed > learned normal (median of hourly means, last 7 days, >= 24 h of data)
   + 15 % and + 2 Hz.
3. Gas servos and dampers: position not following setpoint (|pos - sp| > 10 % for 10 min while enabled) -> alarm;
   travel (sum of |Δpos|) and open/close moves per period -> report and API.
5. Probe health: open circuit (raw 32767 / -32768 for 10 s), frozen value (raw or REAL unchanged 60 min while running),
   jumpy probe (> 6 jumps per hour; jump = temp 25 °C, humidity 15 %, pressure 20).
9. All analog values frozen (>= 5 probes, none changed for 5 min) -> critical: link to S7-300 / analog cards lost.

Approach: one module core/health.py (HealthMonitor) built from what machine.json already holds (kiln / dryer sections,
db_vt drives) + two new drive fields from the extractors (status_word, pid_inc_bit). Alarms are ordinary rule alarms
(area "Equipment health", warning; #9 critical). Stats in table health_stats. Thresholds in config [health].
Non-goals: neighbour-probe drift, PLC changes, current alarm (needs the PLC change described in the findings).
