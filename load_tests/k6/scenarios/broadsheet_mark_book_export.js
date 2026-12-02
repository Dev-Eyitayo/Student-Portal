import http from "k6/http";
import { check, sleep } from "k6";
import { API_PREFIX } from "../config.js";
import { getAuthHeaders } from "../lib/auth.js";

function pickRandom(arr) {
  return arr[Math.floor(Math.random() * arr.length)];
}

function checkExport(res, name) {
  return check(res, {
    [`${name} status 200`]: (r) => r.status === 200,
    [`${name} returns a non-trivial file`]: (r) =>
      r.status !== 200 || (r.body && r.body.byteLength > 2000),
  });
}

export function executeBroadsheetMarkBookExport(manifest) {
  const school = pickRandom(manifest.schools);
  const headers = getAuthHeaders(school.admin.email, school.admin.password);
  if (!headers) {
    sleep(1);
    return;
  }

  const roll = Math.random();

  if (roll < 0.5) {
    const cgId = pickRandom(school.approved_class_group_ids);
    const res = http.get(
      `${API_PREFIX}/computation/broadsheet/export?academic_term_id=${school.active_term_id}&class_group_id=${cgId}`,
      {
        headers,
        responseType: "binary",
        tags: { endpoint: "export_broadsheet_class", group: "exports" },
      }
    );
    checkExport(res, "export_broadsheet_class");
  } else if (roll < 0.8) {
    const levelId = pickRandom(school.academic_level_ids);
    const res = http.get(
      `${API_PREFIX}/computation/broadsheet/export?academic_term_id=${school.active_term_id}&academic_level_id=${levelId}`,
      {
        headers,
        responseType: "binary",
        tags: { endpoint: "export_broadsheet_level", group: "exports" },
      }
    );
    checkExport(res, "export_broadsheet_level");
  } else {
    const res = http.get(
      `${API_PREFIX}/computation/broadsheet/export?academic_term_id=${school.active_term_id}`,
      {
        headers,
        responseType: "binary",
        tags: { endpoint: "export_broadsheet_school", group: "exports" },
      }
    );
    checkExport(res, "export_broadsheet_school");
  }

  const teacher = pickRandom(school.teachers);
  const csId = pickRandom(teacher.class_subject_ids);
  const markBookRoll = Math.random();

  if (markBookRoll < 0.6) {
    const res = http.get(`${API_PREFIX}/assessments/mark-book/export?class_subject_id=${csId}`, {
      headers,
      responseType: "binary",
      tags: { endpoint: "export_mark_book_subject", group: "exports" },
    });
    checkExport(res, "export_mark_book_subject");
  } else {
    const res = http.get(
      `${API_PREFIX}/assessments/mark-book/export?class_subject_id=${csId}&all_arms=true`,
      {
        headers,
        responseType: "binary",
        tags: { endpoint: "export_mark_book_all_arms", group: "exports" },
      }
    );
    checkExport(res, "export_mark_book_all_arms");
  }

  sleep(1 + Math.random());
}
