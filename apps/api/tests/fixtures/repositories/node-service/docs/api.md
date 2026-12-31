# API

| Request | Answer |
| - | - |
| `GET /tasks` | 200 and every task |
| `POST /tasks` with `{"title": "..."}` | 201 and the new task, or 400 without a title |
| `GET /tasks/:id` | 200 and the task, or 404 |
