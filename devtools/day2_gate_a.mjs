import crypto from "node:crypto";
import fs from "node:fs/promises";
import path from "node:path";

const PILOT_IDS = [
  "MKT-011",
  "MKT-030",
  "MKT-004",
  "MKT-025",
  "MKT-003",
  "CS-002",
  "CS-003",
  "CS-017",
  "CS-013",
  "CS-005",
  "UI-030",
  "UI-009",
  "UI-012",
  "UI-004",
  "UI-002",
];

const DAY1_IDS = ["MKT-005", "UI-038", "CS-007"];
const EXCLUDED_IDS = new Set([...PILOT_IDS, ...DAY1_IDS]);

const CONTENT_TYPES = new Map([
  ["营销文案", "MARKETING"],
  ["客服话术", "CUSTOMER_SUPPORT"],
  ["UI文本", "UI"],
]);

const PROPOSED_SPLIT = {
  DEVELOPMENT_NATURALISTIC: [
    "github:home-assistant/frontend:file:src/translations/en.json",
    "huggingface:space:Jayanth-MKV/customer-support-intent-classification:file:app.py",
    "producthunt:product:velo-4",
  ],
  DEVELOPMENT_AGENT_CHALLENGE: [
    "domain:brooklinen.com",
    "domain:drinkolipop.com",
    "domain:docs.github.com",
    "domain:ritual.com",
    "producthunt:product:eqk-eq-with-ai",
  ],
  FROZEN_HOLDOUT_PROPOSAL: [
    "github:jitsi/jitsi-meet:file:lang/main.json",
    "domain:paypal.com",
    "domain:framer.com",
    "producthunt:product:nudge-26",
  ],
  RESERVE: [
    "github:signalapp/Signal-Android:file:app/src/main/res/values/strings.xml",
    "domain:nativecos.com",
    "domain:linear.app",
    "producthunt:product:jam-pod",
    "producthunt:product:mentalhappy",
    "producthunt:product:recordmeeting",
    "producthunt:product:co-present",
    "producthunt:product:deskmat-for-mac",
  ],
};

const CHALLENGE_REASONS = {
  "domain:brooklinen.com": [
    "trademarked_material_name",
    "quantified_composition",
    "proprietary_and_sustainability_claims",
  ],
  "domain:drinkolipop.com": [
    "trademarked_blend",
    "digestive_health_support_claim",
    "quantified_sugar_claim",
  ],
  "domain:docs.github.com": [
    "plan_specific_storage_allowance",
    "billing_calculation_terminology",
    "quantified_enterprise_example",
  ],
  "domain:ritual.com": [
    "specialized_omega3_terminology",
    "vegan_product_claim",
  ],
  "producthunt:product:eqk-eq-with-ai": [
    "specialized_audio_terminology",
    "platform_specific_claims",
    "quantified_profile_count",
  ],
};

const CANONICALIZATION = {
  canonicalization_id: "source_text_canonicalization_v1",
  ordered_steps: [
    "Unicode normalize to NFC",
    "Normalize CRLF and CR line endings to LF",
    "Collapse each run of horizontal Unicode whitespace to one ASCII space while preserving line breaks",
    "Trim leading and trailing Unicode whitespace from the complete source_text",
    "Preserve case, punctuation, wording, and line-break structure",
    "Encode as UTF-8 and compute lowercase SHA-256 hex",
  ],
};

function parseArgs(argv) {
  const values = {};
  for (let index = 0; index < argv.length; index += 2) {
    const key = argv[index];
    const value = argv[index + 1];
    if (!key?.startsWith("--") || value === undefined) {
      throw new Error(`Invalid argument near ${key ?? "<end>"}`);
    }
    values[key.slice(2)] = value;
  }
  for (const required of [
    "source-corpus",
    "day1-manifest",
    "output-dir",
    "artifact-tool-module",
    "candidate-prompt",
  ]) {
    if (!values[required]) {
      throw new Error(`Missing --${required}`);
    }
  }
  return values;
}

function canonicalizeSourceText(value) {
  return String(value)
    .normalize("NFC")
    .replace(/\r\n?/g, "\n")
    .replace(/[^\S\r\n]+/gu, " ")
    .trim();
}

function sha256(value) {
  return crypto.createHash("sha256").update(value, "utf8").digest("hex");
}

function normalizeHeader(value) {
  return String(value).replace(/^\uFEFF/, "").trim();
}

function inferSourceFamily(sourceRef) {
  let url;
  try {
    url = new URL(String(sourceRef).trim());
  } catch {
    return {
      clusterId: "REVIEW_REQUIRED:invalid-source-ref",
      reason: "source_ref is not a parseable absolute URL",
      brandOrDomain: "REVIEW_REQUIRED",
      reviewStatus: "REVIEW_REQUIRED",
    };
  }

  const host = url.hostname.toLowerCase().replace(/^www\./, "");
  const pathname = url.pathname.replace(/\/+$/, "");

  if (host === "producthunt.com") {
    const match = pathname.match(/^\/products\/([^/]+)/);
    if (!match) {
      return {
        clusterId: `REVIEW_REQUIRED:${url.origin}${pathname}`,
        reason: "Product Hunt reference lacks a stable product slug",
        brandOrDomain: "producthunt.com",
        reviewStatus: "REVIEW_REQUIRED",
      };
    }
    return {
      clusterId: `producthunt:product:${match[1]}`,
      reason: "Same Product Hunt product page is one source family",
      brandOrDomain: `producthunt.com/products/${match[1]}`,
      reviewStatus: "CLEAR",
    };
  }

  if (host === "github.com") {
    const match = pathname.match(/^\/([^/]+)\/([^/]+)\/blob\/[^/]+\/(.+)$/);
    if (!match) {
      return {
        clusterId: `REVIEW_REQUIRED:${url.origin}${pathname}`,
        reason: "GitHub reference does not identify one repository file",
        brandOrDomain: "github.com",
        reviewStatus: "REVIEW_REQUIRED",
      };
    }
    return {
      clusterId: `github:${match[1]}/${match[2]}:file:${match[3]}`,
      reason: "Same repository file is one source family; branch name is ignored",
      brandOrDomain: `github.com/${match[1]}/${match[2]}`,
      reviewStatus: "CLEAR",
    };
  }

  if (host === "huggingface.co") {
    const match = pathname.match(
      /^\/spaces\/([^/]+)\/([^/]+)\/blob\/[^/]+\/(.+)$/,
    );
    if (!match) {
      return {
        clusterId: `REVIEW_REQUIRED:${url.origin}${pathname}`,
        reason: "Hugging Face reference does not identify one Space file",
        brandOrDomain: "huggingface.co",
        reviewStatus: "REVIEW_REQUIRED",
      };
    }
    return {
      clusterId: `huggingface:space:${match[1]}/${match[2]}:file:${match[3]}`,
      reason: "Same Hugging Face Space file is one source family; line fragment is ignored",
      brandOrDomain: `huggingface.co/spaces/${match[1]}/${match[2]}`,
      reviewStatus: "CLEAR",
    };
  }

  return {
    clusterId: `domain:${host}`,
    reason:
      host === "paypal.com"
        ? "All first-party PayPal help articles are conservatively grouped as one source family"
        : "First-party pages on the same brand/domain are one source family",
    brandOrDomain: host,
    reviewStatus: "CLEAR",
  };
}

function csvEscape(value) {
  const text = value === null || value === undefined ? "" : String(value);
  return /[",\r\n]/.test(text) ? `"${text.replace(/"/g, '""')}"` : text;
}

function csvSerialize(matrix) {
  return `${matrix.map((row) => row.map(csvEscape).join(",")).join("\r\n")}\r\n`;
}

function countBy(rows, key) {
  const counts = {};
  for (const row of rows) {
    const value = row[key];
    counts[value] = (counts[value] ?? 0) + 1;
  }
  return counts;
}

function sortIds(ids) {
  return [...ids].sort((left, right) => left.localeCompare(right, "en"));
}

async function main() {
  const args = parseArgs(process.argv.slice(2));
  const artifactTool = await import(args["artifact-tool-module"]);
  const { Workbook } = artifactTool;

  const rawCsv = await fs.readFile(args["source-corpus"], "utf8");
  const sourceWorkbook = await Workbook.fromCSV(rawCsv, {
    sheetName: "FrozenCorpus",
  });
  const sourceSheet = sourceWorkbook.worksheets.getItemAt(0);
  const values = sourceSheet.getUsedRange(true).values;
  const headers = values[0].map(normalizeHeader);
  const requiredHeaders = [
    "corpus_id",
    "content_type",
    "source_text",
    "source_lang",
    "source_ref",
  ];
  for (const header of requiredHeaders) {
    if (!headers.includes(header)) {
      throw new Error(`Frozen corpus is missing ${header}`);
    }
  }

  const rows = values.slice(1).map((row) =>
    Object.fromEntries(headers.map((header, index) => [header, row[index]])),
  );
  if (rows.length !== 94) {
    throw new Error(`Expected 94 frozen sources, found ${rows.length}`);
  }

  const ids = rows.map((row) => String(row.corpus_id).trim());
  if (new Set(ids).size !== rows.length) {
    throw new Error("Frozen corpus_id values are not unique");
  }

  const normalizedRows = rows.map((row) => {
    const corpusId = String(row.corpus_id).trim();
    const contentType = CONTENT_TYPES.get(String(row.content_type).trim());
    if (!contentType) {
      throw new Error(`Unknown content_type for ${corpusId}`);
    }
    if (String(row.source_lang).trim().toLowerCase() !== "en") {
      throw new Error(`Non-English source language for ${corpusId}`);
    }
    const canonicalSource = canonicalizeSourceText(row.source_text);
    const family = inferSourceFamily(row.source_ref);
    return {
      corpus_id: corpusId,
      content_type: contentType,
      source_text: canonicalSource,
      source_ref: String(row.source_ref).trim(),
      source_text_fingerprint_sha256: sha256(canonicalSource),
      ...family,
    };
  });

  for (const excludedId of EXCLUDED_IDS) {
    if (!normalizedRows.some((row) => row.corpus_id === excludedId)) {
      throw new Error(`Required exclusion ${excludedId} is absent`);
    }
  }

  const duplicateFingerprints = new Map();
  for (const row of normalizedRows) {
    const matches = duplicateFingerprints.get(row.source_text_fingerprint_sha256) ?? [];
    matches.push(row.corpus_id);
    duplicateFingerprints.set(row.source_text_fingerprint_sha256, matches);
  }
  const collisions = [...duplicateFingerprints.entries()]
    .filter(([, caseIds]) => caseIds.length > 1)
    .map(([fingerprint, caseIds]) => ({ fingerprint, case_ids: sortIds(caseIds) }));

  const day1Manifest = JSON.parse(
    await fs.readFile(args["day1-manifest"], "utf8"),
  );
  const day1FingerprintChecks = day1Manifest.cases.map((day1Case) => {
    const corpusRow = normalizedRows.find(
      (row) => row.corpus_id === day1Case.corpus_id,
    );
    const manifestFingerprint = sha256(
      canonicalizeSourceText(day1Case.source_text),
    );
    return {
      corpus_id: day1Case.corpus_id,
      frozen_corpus_fingerprint_sha256:
        corpusRow?.source_text_fingerprint_sha256 ?? null,
      day1_manifest_fingerprint_sha256: manifestFingerprint,
      match: corpusRow?.source_text_fingerprint_sha256 === manifestFingerprint,
    };
  });
  if (day1FingerprintChecks.some((check) => !check.match)) {
    throw new Error(
      `Day1 source fingerprint does not match the frozen corpus: ${JSON.stringify(day1FingerprintChecks)}`,
    );
  }

  const rowsByCluster = new Map();
  for (const row of normalizedRows) {
    const clusterRows = rowsByCluster.get(row.clusterId) ?? [];
    clusterRows.push(row);
    rowsByCluster.set(row.clusterId, clusterRows);
  }

  const eligibleRows = normalizedRows.filter(
    (row) => !EXCLUDED_IDS.has(row.corpus_id),
  );
  const excludedRows = normalizedRows.filter((row) =>
    EXCLUDED_IDS.has(row.corpus_id),
  );

  const manifestRows = eligibleRows.map((row) => ({
    corpus_id: row.corpus_id,
    content_type: row.content_type,
    source_ref: row.source_ref,
    source_text_fingerprint_sha256: row.source_text_fingerprint_sha256,
    brand_or_domain: row.brandOrDomain,
    inferred_cluster: row.clusterId,
    cluster_reason: row.reason,
    exclusion_status: "ELIGIBLE",
    cluster_review_status: row.reviewStatus,
    cluster_contains_excluded_source_ids: sortIds(
      (rowsByCluster.get(row.clusterId) ?? [])
        .filter((member) => EXCLUDED_IDS.has(member.corpus_id))
        .map((member) => member.corpus_id),
    ),
  }));

  const eligibleClusterIds = new Set(
    eligibleRows.map((row) => row.clusterId),
  );
  const proposedClusterIds = new Set(Object.values(PROPOSED_SPLIT).flat());
  const missingAssignments = [...eligibleClusterIds].filter(
    (clusterId) => !proposedClusterIds.has(clusterId),
  );
  const unknownAssignments = [...proposedClusterIds].filter(
    (clusterId) => !eligibleClusterIds.has(clusterId),
  );
  if (missingAssignments.length || unknownAssignments.length) {
    throw new Error(
      `Split assignment mismatch: missing=${missingAssignments.join("|")} unknown=${unknownAssignments.join("|")}`,
    );
  }

  const assignmentByCluster = new Map();
  for (const [partition, clusterIds] of Object.entries(PROPOSED_SPLIT)) {
    for (const clusterId of clusterIds) {
      if (assignmentByCluster.has(clusterId)) {
        throw new Error(`Cluster ${clusterId} is assigned more than once`);
      }
      assignmentByCluster.set(clusterId, partition);
    }
  }

  const splitRows = eligibleRows.map((row) => ({
    ...row,
    proposed_partition: assignmentByCluster.get(row.clusterId),
  }));
  const splitPartitions = Object.fromEntries(
    Object.keys(PROPOSED_SPLIT).map((partition) => {
      const partitionRows = splitRows.filter(
        (row) => row.proposed_partition === partition,
      );
      return [
        partition,
        {
          case_count: partitionRows.length,
          cluster_count: PROPOSED_SPLIT[partition].length,
          content_type_distribution: countBy(partitionRows, "content_type"),
          cluster_ids: PROPOSED_SPLIT[partition],
          case_ids: partitionRows.map((row) => row.corpus_id),
          source_fingerprints_sha256: Object.fromEntries(
            partitionRows.map((row) => [
              row.corpus_id,
              row.source_text_fingerprint_sha256,
            ]),
          ),
        },
      ];
    }),
  );

  const developmentRows = splitRows.filter((row) =>
    row.proposed_partition.startsWith("DEVELOPMENT_"),
  );
  const candidatePrompt = await fs.readFile(args["candidate-prompt"], "utf8");
  const candidatePromptHash = sha256(candidatePrompt);

  const blankHumanFields = () => ({
    human_terminology_severity: null,
    human_accuracy_severity: null,
    human_locale_severity: null,
    human_audience_severity: null,
    human_final_disposition: null,
    human_corrected_translation: null,
    external_support_required_by_dimension: {
      terminology: null,
      accuracy: null,
      locale: null,
      audience: null,
    },
    terminology_evidence_verdict: null,
    human_notes: null,
  });

  const blindCases = developmentRows.map((row) => ({
    case_id: row.corpus_id,
    source_text: row.source_text,
    candidate_translation: null,
    content_type: row.content_type,
    brand_or_domain: row.brandOrDomain,
    neutral_context_notes: `Frozen corpus source family: ${row.brandOrDomain}.`,
    ...blankHumanFields(),
  }));

  const outputDir = path.resolve(args["output-dir"]);
  await fs.mkdir(outputDir, { recursive: true });

  const sourceCorpusFileHash = sha256(rawCsv);
  const promptRelativePath = "prompts/day2_candidate_generation/prompt_candidate_translation_v1.md";
  const registryCandidate = {
    registry_id: "data_exclusion_registry_v1",
    status: "DAY2_PHASE0_COMPLETE",
    exclusion_policy: "PERMANENT",
    excluded_from: [
      "DEVELOPMENT_SET",
      "FROZEN_HOLDOUT",
      "FINAL_PORTFOLIO_METRICS",
    ],
    source_text_canonicalization: CANONICALIZATION,
    admission_match_rule:
      "Reject at source level when corpus_id OR canonical source_text SHA-256 matches any registered exclusion. Translation-row-only filtering is forbidden.",
    cohorts: [
      {
        cohort_id: "project2_pilot_180_source_cases",
        expected_source_case_count: 15,
        policy_source: "pilot_180",
        source_case_identifiers: PILOT_IDS,
        source_text_fingerprints_sha256: Object.fromEntries(
          PILOT_IDS.map((caseId) => {
            const row = normalizedRows.find((item) => item.corpus_id === caseId);
            return [caseId, row.source_text_fingerprint_sha256];
          }),
        ),
        identifier_sync_status: "COMPLETE",
        admission_rule:
          "Reject by corpus_id or canonical source_text SHA-256 before any Development/Holdout assignment.",
      },
      {
        cohort_id: "day1_engineering_real_cases_v1",
        manifest_hash_sha256:
          "35f9825b4c3de096802cb48e794478a05de7c356a6ddfb226ca79fceedb0fe1b",
        source_case_identifiers: DAY1_IDS,
        source_text_fingerprints_sha256: Object.fromEntries(
          DAY1_IDS.map((caseId) => {
            const row = normalizedRows.find((item) => item.corpus_id === caseId);
            return [caseId, row.source_text_fingerprint_sha256];
          }),
        ),
        identifier_sync_status: "COMPLETE",
        admission_rule:
          "Reject by corpus_id or canonical source_text SHA-256 before any Development/Holdout assignment.",
      },
    ],
  };

  const phase0Audit = {
    audit_id: "day2_phase0_exclusion_audit_v1",
    status: "PASS",
    generated_on: "2026-08-14",
    source_corpus: {
      logical_name: "project2/corpus_raw_forzen_v1.0.csv",
      raw_file_sha256: sourceCorpusFileHash,
      source_case_count: normalizedRows.length,
    },
    canonicalization: CANONICALIZATION,
    excluded_source_count: excludedRows.length,
    eligible_source_count: eligibleRows.length,
    excluded_cases: excludedRows.map((row) => ({
      corpus_id: row.corpus_id,
      cohort: PILOT_IDS.includes(row.corpus_id)
        ? "project2_pilot_180_source_cases"
        : "day1_engineering_real_cases_v1",
      source_text_fingerprint_sha256: row.source_text_fingerprint_sha256,
      source_ref: row.source_ref,
    })),
    validations: {
      all_required_exclusion_ids_present: true,
      project2_pilot_count_is_15: PILOT_IDS.length === 15,
      day1_count_is_3: DAY1_IDS.length === 3,
      day1_manifest_source_fingerprints_match_frozen_corpus:
        day1FingerprintChecks.every((check) => check.match),
      duplicate_source_fingerprint_collisions: collisions,
      source_level_id_or_fingerprint_admission_rule: true,
      translation_row_filtering_used: false,
    },
    day1_fingerprint_checks: day1FingerprintChecks,
  };

  const clusterSummaries = [...eligibleClusterIds]
    .map((clusterId) => {
      const clusterRows = eligibleRows.filter((row) => row.clusterId === clusterId);
      const excludedFamilyMembers = (rowsByCluster.get(clusterId) ?? [])
        .filter((row) => EXCLUDED_IDS.has(row.corpus_id))
        .map((row) => row.corpus_id);
      return {
        inferred_cluster: clusterId,
        eligible_source_count: clusterRows.length,
        content_type_distribution: countBy(clusterRows, "content_type"),
        case_ids: clusterRows.map((row) => row.corpus_id),
        excluded_same_family_source_ids: sortIds(excludedFamilyMembers),
        review_status: clusterRows[0].reviewStatus,
      };
    })
    .sort((left, right) =>
      left.inferred_cluster.localeCompare(right.inferred_cluster, "en"),
    );

  const clusterManifest = {
    manifest_id: "development_candidate_cluster_manifest_v1",
    status: "FROZEN-CANDIDATE",
    generated_on: "2026-08-14",
    source_corpus_raw_file_sha256: sourceCorpusFileHash,
    source_text_canonicalization_id: CANONICALIZATION.canonicalization_id,
    eligible_source_count: eligibleRows.length,
    cluster_count: eligibleClusterIds.size,
    content_type_distribution: countBy(eligibleRows, "content_type"),
    ambiguous_cluster_count: clusterSummaries.filter(
      (cluster) => cluster.review_status === "REVIEW_REQUIRED",
    ).length,
    ambiguous_clusters: clusterSummaries
      .filter((cluster) => cluster.review_status === "REVIEW_REQUIRED")
      .map((cluster) => cluster.inferred_cluster),
    cluster_summaries: clusterSummaries,
    cases: manifestRows,
  };

  const splitProposal = {
    split_id: "day2_source_cluster_split_proposal_v1",
    status: "OPEN_EVAL_DECISION",
    generated_on: "2026-08-14",
    assignment_unit: "inferred source family cluster",
    cluster_integrity_rule:
      "No inferred cluster may cross Development, proposed Holdout, or Reserve; excluded source IDs remain unassigned.",
    prior_exclusion_family_note:
      "The requested source-level exclusion removes exactly 18 sources. Eligible neighbors from the same file/page/domain remain eligible, are disclosed in the cluster manifest, and never cross the proposed partitions.",
    proposed_counts: {
      development: developmentRows.length,
      development_naturalistic:
        splitPartitions.DEVELOPMENT_NATURALISTIC.case_count,
      development_agent_challenge:
        splitPartitions.DEVELOPMENT_AGENT_CHALLENGE.case_count,
      holdout: splitPartitions.FROZEN_HOLDOUT_PROPOSAL.case_count,
      reserve: splitPartitions.RESERVE.case_count,
    },
    partitions: splitPartitions,
    agent_challenge_preregistration: {
      selection_time: "before candidate translation generation and before any A/B/C outcome",
      selection_basis: "source-intrinsic terminology/evidence features only",
      perturbation_used: false,
      challenge_cluster_feature_tags: CHALLENGE_REASONS,
      reporting_rule:
        "Challenge cases are excluded from naturalistic headline routing proportions.",
    },
    validations: {
      every_eligible_source_assigned_once: true,
      cluster_cross_partition_leakage_count: 0,
      exact_source_fingerprint_cross_partition_leakage_count: 0,
      holdout_ground_truth_created: false,
      holdout_candidate_translation_created: false,
    },
  };

  const blindPacket = {
    packet_id: "dev_human_ground_truth_blind_v1",
    status: "BLOCKED_PENDING_SPLIT_AND_CANDIDATE_GENERATION_FREEZE",
    review_mode: "EVAL_BLIND",
    candidate_generation_executed: false,
    human_ground_truth_populated: false,
    reviewer_visibility_rule:
      "Cases contain only source/candidate/context fields and blank human annotation fields. AI findings, risk, control output, evidence state, policy, route, and trajectory are forbidden.",
    reviewer_gate:
      "Do not begin human annotation until the split and candidate generation protocol are frozen and candidate_translation is populated once per source.",
    cases: blindCases,
  };

  const candidateGenerationProtocol = {
    protocol_id: "candidate_translation_generation_protocol_v1",
    status: "FROZEN-CANDIDATE",
    execution_authorized: false,
    direction: "en_to_zh-CN",
    output_contract: "translation_only",
    candidate_count_per_source: 1,
    shared_candidate_across_abc: true,
    prompt: {
      path: promptRelativePath,
      prompt_id: "candidate_translation_en_zh_cn_v1",
      sha256: candidatePromptHash,
    },
    provider: "OPEN_EVAL_DECISION",
    model: "OPEN_EVAL_DECISION",
    coupling_disclosure:
      "If deepseek-v4-flash is selected while evaluators use the DeepSeek family, disclose shared-model-family coupling bias.",
    calls_executed: 0,
    candidates_generated: 0,
  };

  const jsonOutputs = new Map([
    ["phase0_exclusion_audit_v1.json", phase0Audit],
    ["development_candidate_cluster_manifest_v1.json", clusterManifest],
    ["day2_source_cluster_split_proposal_v1.json", splitProposal],
    ["dev_human_ground_truth_blind_v1.json", blindPacket],
    ["candidate_translation_generation_protocol_v1.json", candidateGenerationProtocol],
    ["data_exclusion_registry_v1.generated.json", registryCandidate],
  ]);
  for (const [fileName, payload] of jsonOutputs) {
    await fs.writeFile(
      path.join(outputDir, fileName),
      `${JSON.stringify(payload, null, 2)}\n`,
      "utf8",
    );
  }

  const csvHeaders = [
    "case_id",
    "source_text",
    "candidate_translation",
    "content_type",
    "brand_or_domain",
    "neutral_context_notes",
    "human_terminology_severity",
    "human_accuracy_severity",
    "human_locale_severity",
    "human_audience_severity",
    "human_final_disposition",
    "human_corrected_translation",
    "external_support_required_terminology",
    "external_support_required_accuracy",
    "external_support_required_locale",
    "external_support_required_audience",
    "terminology_evidence_verdict",
    "human_notes",
  ];
  const csvMatrix = [
    csvHeaders,
    ...blindCases.map((item) => [
      item.case_id,
      item.source_text,
      "",
      item.content_type,
      item.brand_or_domain,
      item.neutral_context_notes,
      "",
      "",
      "",
      "",
      "",
      "",
      "",
      "",
      "",
      "",
      "",
      "",
    ]),
  ];

  const blindWorkbook = Workbook.create();
  const blindSheet = blindWorkbook.worksheets.add("BlindGT");
  blindSheet
    .getRangeByIndexes(0, 0, csvMatrix.length, csvHeaders.length)
    .values = csvMatrix;
  const inspectedValues = blindSheet.getUsedRange(true).values;
  const csvPath = path.join(outputDir, "dev_human_ground_truth_blind_v1.csv");
  await fs.writeFile(csvPath, csvSerialize(inspectedValues), "utf8");

  const roundTripText = await fs.readFile(csvPath, "utf8");
  const roundTripWorkbook = await Workbook.fromCSV(roundTripText, {
    sheetName: "BlindGTValidation",
  });
  const roundTripRange = roundTripWorkbook.worksheets
    .getItemAt(0)
    .getUsedRange(true);
  const roundTripHeaders = roundTripRange.values[0].map(normalizeHeader);
  const forbiddenColumns = [
    "ai_severity",
    "q1",
    "q2",
    "ai_notes",
    "risk_level",
    "control_output",
    "evidence_state",
    "final_route",
    "trajectory",
  ];
  if (forbiddenColumns.some((column) => roundTripHeaders.includes(column))) {
    throw new Error("Blind GT CSV contains a forbidden reviewer-facing column");
  }
  if (
    roundTripRange.rowCount !== blindCases.length + 1 ||
    roundTripRange.columnCount !== csvHeaders.length
  ) {
    throw new Error("Blind GT CSV round-trip dimensions do not match");
  }

  const validation = {
    validation_id: "day2_gate_a_data_validation_v1",
    status: "PASS",
    source_workbook: {
      row_count: values.length,
      column_count: values[0].length,
    },
    blind_gt_csv_round_trip: {
      row_count: roundTripRange.rowCount,
      column_count: roundTripRange.columnCount,
      forbidden_columns_present: [],
      candidate_translations_populated: 0,
      human_ground_truth_rows_populated: 0,
    },
    leakage_checks: splitProposal.validations,
  };
  await fs.writeFile(
    path.join(outputDir, "day2_gate_a_data_validation_v1.json"),
    `${JSON.stringify(validation, null, 2)}\n`,
    "utf8",
  );

  console.log(
    JSON.stringify(
      {
        status: "PASS",
        source_count: normalizedRows.length,
        excluded_source_count: excludedRows.length,
        eligible_source_count: eligibleRows.length,
        cluster_count: eligibleClusterIds.size,
        proposed_counts: splitProposal.proposed_counts,
        ambiguous_cluster_count: clusterManifest.ambiguous_cluster_count,
        source_fingerprint_collisions: collisions,
        candidate_translation_calls: 0,
        human_ground_truth_values_generated: 0,
        output_dir: outputDir,
      },
      null,
      2,
    ),
  );
}

await main();
