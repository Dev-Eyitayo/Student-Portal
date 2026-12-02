import http from "k6/http";
import exec from "k6/execution";
import { check, sleep } from "k6";
import { API_PREFIX } from "../config.js";
import { getAuthHeaders } from "../lib/auth.js";

export function executePromotionRush(manifest) {
  const pairs = [];
  for (const school of manifest.schools) {
    for (const promo of school.promotions || []) {
      pairs.push({ school, promo });
    }
  }
  if (pairs.length === 0) {
    sleep(1);
    return;
  }

  const vuId = exec.vu.idInTest;
  const { school, promo } = pairs[(vuId - 1) % pairs.length];
  const headers = getAuthHeaders(school.admin.email, school.admin.password);
  if (!headers) {
    sleep(1);
    return;
  }

  const payload = {
    target_session_id: school.promotion_target_session_id,
    target_class_group_id: promo.target_class_group_id,
    carry_forward_electives: true,
  };
  const queueRes = http.post(
    `${API_PREFIX}/structure/class-groups/${promo.source_class_group_id}/promote`,
    JSON.stringify(payload),
    {
      headers,
      tags: { endpoint: "promote_class_group", group: "promotion" },
    }
  );
  const queued = check(queueRes, {
    "promote_class_group 202": (r) => r.status === 202,
    "promote_class_group returns a task_id": (r) => Boolean(r.json("data.task_id")),
  });
  if (!queued) {
    return;
  }

  const taskId = queueRes.json("data.task_id");
  let finalStatus = queueRes.json("data.promotion_status");
  for (let i = 0; i < 20 && finalStatus !== "COMPLETED" && finalStatus !== "FAILED"; i++) {
    sleep(1);
    const pollRes = http.get(
      `${API_PREFIX}/structure/class-groups/${promo.source_class_group_id}/jobs/${taskId}`,
      {
        headers,
        tags: { endpoint: "promote_class_group_job_status", group: "reads" },
      }
    );
    if (pollRes.status === 200) {
      finalStatus = pollRes.json("data.promotion_status");
    }
  }

  check(
    { finalStatus },
    { "promote_class_group job reaches COMPLETED": (r) => r.finalStatus === "COMPLETED" }
  );
}
