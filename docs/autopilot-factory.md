# The autopilot factory: expected behavior

This file tells what the board does when the autopilot is on. Use it as the baseline for each change to the board.
When a change and this file disagree, change one of them in the same pull request.

"The owner" is the person that a project's autopilot works for. The owner sets the autopilot on the Departments page.

## 1. Roles

**The owner leads the factory. The owner does not work in it.**

- The owner talks to the factory: asks what it does, raises concerns and gives goals.
- The owner watches the roadmap, the reports and the items, and corrects the direction.
- The owner approves or declines process improvements.

**The agents run the factory, as an engineering organization does.**

- The agents own the roadmap. They add, split, order, schedule and close the work.
- No item is parked. Each open item is ready to build, waits for a named item or a date that the board checks,
  or is a step in My actions. The agents close each other item and give the reason.
- The agents fill in the board's forms: new items, child items, dates, signals and improvement proposals.
- The agents do each step that they can do themselves: run checks again, fix failures and merge approved
  pull requests.
- The agents follow the board's process (plan, build, review, merge) and report through it.

**The Factory QA Agent keeps the flow smooth.** It is one agent session that is always on. It is not a work
item and holds no work slot. It is off in a new board.

- The board tells the Factory QA Agent about each condition that stops the flow: a session that is quiet for
  6 hours, a session that stopped before it finished, a session that waits for the owner for 24 hours, and each
  open factory alert.
- The board tells the Factory QA Agent when agent places are free and each open item waits. When no item waits,
  the factory has no more work, and the board does not send this condition.
- The Factory QA Agent checks each wait in roadmap order. It ends a wait for another item when the work does not
  need that item. It records each wait and its action, and the Alerts page shows the record.
- The Factory QA Agent finds the cause of a fault and proposes the repair as a pull request. A second model
  reviews the pull request.
- After two failed repairs of the same fault, the Factory QA Agent stops and tells the owner what it found.
- A note that the owner must read shows as one factory alert. A new note replaces it.
- The Alerts page and the Agents page show whether the Factory QA Agent works now or waits for a message.
- When the Factory QA Agent does not run, the board starts it again after 5 minutes and opens a factory alert.

## 2. Talk to the factory

- The board has a "Talk to the factory" page. The owner types a message, and the factory lead answers.
- The page shows the lead's thinking when it is complete, then the answer.
- The lead knows the board's state: the open items with their detail and roadmap days, the agent sessions with
  their reports, the plan usage, the autopilot's queue, the merges, My actions and the newest board events.
  Each message also sends the newest twelve messages of the conversation again.
- The lead can act on a message. For example, it records a new goal as an item, and the factory then plans,
  splits, schedules and builds it.
- The conversation stays on the page. The owner can start a new conversation. The earlier messages then leave
  the page, and the board keeps them in its database.
- The board stores the lead's answer also when the page closes before the answer is complete.

## 3. My actions

- My actions holds only the actions that a person must take.
- Most of them are direction questions: which main goal comes first.
- The agents ask the owner only about something outside the planned scope. The agents decide all that the
  roadmap and an item's plan cover.
- Each request is clear and uses everyday words. The technical details stay on the item page, below the request.
- Very few actions ask for a step: a repository setting, a sign-in, a command that needs administrator rights.
- Progress is never an action. Progress goes to the item page and its history.
- The board sends an agent's first question or blocker back to the agent. The agent checks it against the rule
  above. Only when the agent sends it a second time does the owner get it.
- A wait and a retry are never an action. For example, the board tries to publish an approved branch each
  minute, and the owner gets an action only when that has failed for 30 minutes.
- No action stops other work. A session that waits for the owner holds no work slot.
- An agent that stops before it finishes is never an action. The board reminds it one time, or starts it again
  one time. If that does not help, the board starts it again each 30 minutes, with another tool when one is free.
- A tool that cannot start an agent does not stop the autopilot. The board gives the item to the next tool.
  When no tool can start an agent, the autopilot stays on and tries again each minute. The owner gets one note,
  which closes by itself when an agent starts.
- The first sentence of each action is the exact step. A recommendation follows it.
- An improvement proposal is also an action: the owner approves or declines it.

## 4. Process improvements

- "Improvements" covers improvements to the factory's process and to flow.
- An agent that keeps hitting the same blocker proposes an improvement.
- The proposal makes the case: the problem, why it matters, the expected benefit, the cost and the risk.
- The proposal names one measure that the change must make lower: lead time, rework (changes requested for each
  delivered item), tokens for each delivered item, or requests to the owner for each item.
- The Improvements page lists each improvement with its measure and its state.
- The owner approves or declines each proposal. Only an approved proposal is built.

## 5. Limits for the agents

- The agents do not change the records in the board's database directly: no edits to items, approvals, actions
  or the audit record. They change the board only through the board's own report channel.
- The agents cannot approve their own work. Only a person closes a "My actions" item.
- A model that did not build a change reviews it.

## 6. Pages and forms

- Each page shows the real work: agent sessions, pull requests, plans, builds, reviews, merges, signals,
  investigations and improvements.
- A page with no data says what fills it and when.
- The manual forms stay, so that a person can step in at any point.
- Each form says who fills it in: "The agents do this" or "Only you".
- The header counts the agent sessions that work now.

## 7. Limits that stay

- Repository settings (rulesets, secrets, collaborators, workflow settings) stay with the people of the project.
- A commit or a pull request of an agent carries no credit line for an AI tool. The person who directs the work
  is the author.
- Open pull requests are not closed in bulk. The agents merge, fix or close each one on its merits.
