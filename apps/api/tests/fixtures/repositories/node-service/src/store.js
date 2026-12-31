"use strict";

/** Keeps tasks in memory, in the order in which they were added. */
class TaskStore {
  constructor() {
    this.tasks = new Map();
    this.nextId = 1;
  }

  list() {
    return [...this.tasks.values()];
  }

  get(id) {
    return this.tasks.get(id) ?? null;
  }

  add(title) {
    const task = { id: this.nextId, title, done: false };
    this.nextId += 1;
    this.tasks.set(task.id, task);
    return task;
  }
}

module.exports = { TaskStore };
