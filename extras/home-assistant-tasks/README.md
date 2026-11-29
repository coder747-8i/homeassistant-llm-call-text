# Calendar, tasks with due dates, and a morning message

Lets your assistant add calendar events and tasks with due dates, and sends you a chat message
in the morning when tasks are due.

## 1. Calendar and lists

Settings → Devices & services → Add integration:

- **Local Calendar**, named `Calendar` (gives `calendar.calendar`)
- **Local To-do**, named `Tasks` (gives `todo.tasks`)

Then Settings → Voice assistants → Expose: expose both (and your Shopping list) to Assist.
Home Assistant's own tools already let the AI read the calendar and add, read and tick off list items.

## 2. Tools for the AI

Add [`scripts.yaml`](scripts.yaml) to your `scripts.yaml` (or paste each into a new script in YAML mode),
reload scripts, and expose **Add calendar event** and **Add task** to Assist.

- *Add calendar event*: title, start (`YYYY-MM-DD HH:MM`, or a date for all-day), optional end, location, notes.
- *Add task*: task, optional due date or time; calling it again with the same task changes the due date.

## 3. Tell the AI about them

Add to your agent's instructions (Settings → Voice assistants → your agent). Small models are bad at
date arithmetic, so give them a table of dates:

```
Upcoming dates (use these, never calculate dates yourself): today is {{ now().strftime('%A %Y-%m-%d') }}, tomorrow is {{ (now() + timedelta(days=1)).strftime('%A %Y-%m-%d') }}.{% for i in range(2, 14) %} {{ (now() + timedelta(days=i)).strftime('%A %Y-%m-%d') }}{% if i < 7 %} (this {{ (now() + timedelta(days=i)).strftime('%A') }}){% else %} (next {{ (now() + timedelta(days=i)).strftime('%A') }}){% endif %}.{% endfor %}

- Calendar: to add, book or schedule something, call the Add calendar event tool, then confirm the day and time back in words.
- Lists: Shopping list is for things to buy, Tasks is for jobs and to-dos. To add a task, or give one a due date, use the Add task tool.
```

## 4. Morning message

Add [`automation.yaml`](automation.yaml) to `automations.yaml` (or paste it into a new automation in
YAML mode). At 07:00, if anything on Tasks is due today or overdue, it fires `emma_call_message`
and the bot sends you something like:

> Good morning! You have 2 tasks today: Pay the gas bill and Call the dentist at 10:00 AM. Still to do from before: Wash the car.

Change the time in the trigger. Nothing is sent on days with nothing due.
