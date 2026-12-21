from os_acm.integration.permissions import add_permission

add_permission("tms.task.create", "Create TMS tasks")
add_permission("tms.task.list", "List own or assigned TMS tasks")
add_permission("tms.task.list.all", "List all TMS tasks and admin timeline")
add_permission("tms.task.read", "Read TMS task details, progress, and timeline")
add_permission("tms.task.update", "Update own or assigned TMS tasks")
add_permission("tms.task.delete", "Delete TMS tasks")
add_permission("tms.task.manage.all", "Manage all TMS tasks, priorities, and revisions")
add_permission("tms.task.approve", "Approve or reject TMS task creation, update, and block requests")

add_permission("tms.subtask.create", "Create TMS sub-tasks")
add_permission("tms.subtask.list", "List own or assigned TMS sub-tasks")
add_permission("tms.subtask.list.all", "List all TMS sub-tasks")
add_permission("tms.subtask.read", "Read TMS sub-task details")
add_permission("tms.subtask.update", "Update or complete TMS sub-tasks")
add_permission("tms.subtask.delete", "Delete TMS sub-tasks")
add_permission("tms.subtask.approve", "Approve or reject TMS sub-task creation and update requests")

add_permission("tms.activity.create", "Log TMS activities on sub-tasks")
add_permission("tms.activity.list", "List own TMS activities")
add_permission("tms.activity.list.all", "List all TMS activities")
add_permission("tms.activity.read", "Read TMS activity details")
add_permission("tms.activity.update", "Update TMS activities")
add_permission("tms.activity.delete", "Delete TMS activities")

add_permission("tms.dashboard.read", "View TMS dashboard")
add_permission("tms.audit_log.list", "View own TMS audit logs")
add_permission("tms.audit_log.list.all", "View all TMS audit logs")
