import { createHash } from "node:crypto";
import { access, cp, mkdir, readFile, rm, writeFile } from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const etlSourceReportDir = path.join(root, "powerbi", "ETL Migration Assessment.Report");
const databricksSourceReportDir = path.join(root, "powerbi", "Databricks Migration Assessment.Report");
const options = parseOptions(process.argv.slice(2));
const visualSchema =
  "https://developer.microsoft.com/json-schemas/fabric/item/report/definition/visualContainer/2.9.0/schema.json";
const pageSchema =
  "https://developer.microsoft.com/json-schemas/fabric/item/report/definition/page/2.1.0/schema.json";

const etlPageDefinitions = [
  {
    key: "executive",
    name: "Executive Summary",
    visuals: [
      title(
        "exec-title",
        "Executive Portfolio Summary",
        "Automation readiness, wave composition, and priority migration candidates across retained assessments",
      ),
      slicer("exec-run", 696, 12, 200, "AssessmentRun", "RunLabel", "Assessment run"),
      slicer("exec-source", 908, 12, 140, "WorkflowAssessment", "SourcePlatform", "Source"),
      hierarchySlicer("exec-domain-owner", 1060, 12, 196, "Domain / owner"),
      cards("exec-kpis", 24, 96, 1232, [
        ["WorkflowAssessment", "Assessed Assets KPI", "Assessed Workflows"],
        ["WorkflowAssessment", "Quick-Win % KPI", "Quick-Win %"],
        ["WorkflowAssessment", "High Complexity KPI", "High Complexity"],
        ["CapacityProfile", "Total Complexity Units KPI", "Complexity Units"],
      ]),
      chart(
        "exec-wave-target",
        "Migration waves (Wave 1–4) by recommended target",
        "barChart",
        24,
        228,
        604,
        232,
        "WorkflowAssessment",
        "RecommendedTarget",
        [
          measure("WorkflowAssessment", "Wave 1 Assets", "Wave 1"),
          measure("WorkflowAssessment", "Wave 2 Assets", "Wave 2"),
          measure("WorkflowAssessment", "Wave 3 Assets", "Wave 3"),
          measure("WorkflowAssessment", "Wave 4 Assets", "Wave 4"),
        ],
        undefined,
      ),
      chart(
        "exec-platform-band",
        "Estate complexity by source platform",
        "barChart",
        652,
        228,
        604,
        232,
        "WorkflowAssessment",
        "SourcePlatform",
        measure("WorkflowAssessment", "Assessed Assets"),
        column("WorkflowAssessment", "ComplexityBand"),
      ),
      table(
        "exec-priority-table",
        24,
        476,
        1232,
        224,
        "Priority & high-complexity workflows",
        [
          column("WorkflowAssessment", "WorkflowPath", "Workflow", 290),
          column("WorkflowAssessment", "ComplexityBand", "Band", 90),
          column("WorkflowAssessment", "ComplexityScore", "Score", 70),
          column("WorkflowAssessment", "RecommendedTarget", "Implementation Route", 165),
          measure("WorkflowAssessment", "Migration Stage Label", "Wave", 90),
          column("WorkflowAssessment", "RecommendationReason", "Rationale", 495),
        ],
        undefined,
        descendingColumnSort("WorkflowAssessment", "ComplexityScore"),
      ),
    ],
  },
  {
    key: "waves",
    name: "Wave Plan",
    visuals: [
      title(
        "wave-title",
        "Wave & Delivery Plan",
        "Complexity and implementation route determine Wave 1 through Wave 4; unsupported work can escalate sequencing",
      ),
      slicer("wave-run", 696, 12, 200, "AssessmentRun", "RunLabel", "Assessment run"),
      slicer("wave-filter", 908, 12, 140, "WorkflowAssessment", "RecommendedTarget", "Route"),
      hierarchySlicer("wave-domain-owner", 1060, 12, 196, "Domain / owner"),
      cards("wave-kpis", 24, 96, 1232, [
        ["WorkflowAssessment", "Wave 1 KPI", "Wave 1 (Foundation)"],
        ["WorkflowAssessment", "Wave 2 KPI", "Wave 2 (Pilot)"],
        ["WorkflowAssessment", "Wave 3 KPI", "Wave 3 (Scale-out)"],
        ["WorkflowAssessment", "Wave 4 KPI", "Wave 4 (Redesign)"],
      ]),
      matrix(
        "wave-matrix",
        "Wave 1–4 breakdown by implementation route & platform",
        24,
        228,
        604,
        224,
        [column("WorkflowAssessment", "RecommendedTarget"), column("WorkflowAssessment", "SourcePlatform")],
        [],
        [
          measure("WorkflowAssessment", "Wave 1 Assets", "Wave 1"),
          measure("WorkflowAssessment", "Wave 2 Assets", "Wave 2"),
          measure("WorkflowAssessment", "Wave 3 Assets", "Wave 3"),
          measure("WorkflowAssessment", "Wave 4 Assets", "Wave 4"),
          measure("WorkflowAssessment", "Assessed Assets", "Total"),
        ],
      ),
      chart(
        "wave-support",
        "Component automation coverage",
        "barChart",
        652,
        228,
        604,
        224,
        "ToolInventory",
        "SupportCategory",
        measure("ToolInventory", "Mapped Components"),
        undefined,
        undefined,
        descendingMeasureSort("ToolInventory", "Mapped Components"),
      ),
      table(
        "wave-backlog",
        24,
        468,
        1232,
        232,
        "Sequenced migration backlog",
        [
          column("WorkflowAssessment", "WorkflowPath", "Workflow", 300),
          measure("WorkflowAssessment", "Migration Stage Label", "Wave", 95),
          column("WorkflowAssessment", "RecommendedTarget", "Implementation Route", 170),
          column("WorkflowAssessment", "ComplexityScore", "Score", 75),
          column("WorkflowAssessment", "RecommendationReason", "Rationale", 560),
        ],
        undefined,
        descendingColumnSort("WorkflowAssessment", "ComplexityScore"),
      ),
    ],
  },
  {
    key: "blockers",
    name: "Blockers & Risks",
    visuals: [
      title(
        "risk-title",
        "Portfolio Blockers & Risks",
        "Unsupported legacy tools, manual engineering effort drivers, and parser findings",
      ),
      slicer("risk-run", 696, 12, 200, "AssessmentRun", "RunLabel", "Assessment run"),
      slicer("risk-source", 908, 12, 140, "WorkflowAssessment", "SourcePlatform", "Source"),
      hierarchySlicer("risk-domain-owner", 1060, 12, 196, "Domain / owner"),
      cards("risk-kpis", 24, 96, 1232, [
        ["WorkflowAssessment", "Manual Review KPI", "Manual Review Workflows"],
        ["ToolInventory", "Manual Tool Components KPI", "Manual Tool Components"],
        ["Dependency", "Dependencies KPI", "Dependencies"],
        ["Finding", "Static Findings KPI", "Static Findings"],
      ]),
      chart(
        "risk-manual-tools",
        "Source tools requiring manual engineering",
        "barChart",
        24,
        228,
        460,
        232,
        "ToolInventory",
        "ToolName",
        measure("ToolInventory", "Manual Tool Components"),
        undefined,
        [categoricalFilter("ToolInventory", "SupportCategory", ["manual", "unsupported"], "risk-support-cat")],
        descendingMeasureSort("ToolInventory", "Manual Tool Components"),
      ),
      table(
        "risk-workflow-summary",
        500,
        228,
        756,
        232,
        "Workflows with blockers & findings",
        [
          column("WorkflowAssessment", "WorkflowPath", "Workflow", 310),
          column("WorkflowAssessment", "RecommendedTarget", "Implementation Route", 165),
          measure("ToolInventory", "Manual Tool Components", "Manual Tools", 120),
          measure("Finding", "Static Findings", "Findings", 110),
        ],
        undefined,
        descendingMeasureSort("Finding", "Static Findings"),
      ),
      table(
        "risk-findings",
        24,
        476,
        1232,
        224,
        "Parser & unsupported-tool findings",
        [
          column("WorkflowAssessment", "WorkflowPath", "Workflow", 310),
          column("Finding", "FindingType", "Type", 145),
          column("Finding", "FindingText", "Finding Detail", 745),
        ],
        [categoricalFilter("Finding", "FindingType", ["UnsupportedTool", "Parser"], "risk-finding-types")],
      ),
    ],
  },
  {
    key: "capacity",
    name: "Fabric Capacity",
    visuals: [
      title(
        "cap-title",
        "Fabric Capacity & F-SKU Sizing",
        "Smoothed Minimum F-SKU with Balanced and Peak references plus Azure Retail monthly pricing",
      ),
      slicer("cap-run", 696, 12, 200, "AssessmentRun", "RunLabel", "Assessment run"),
      slicer("cap-target", 908, 12, 140, "WorkflowAssessment", "RecommendedTarget", "Route"),
      hierarchySlicer("cap-domain-owner", 1060, 12, 196, "Domain / owner"),
      cards("cap-kpis", 24, 96, 1232, [
        ["CapacityProfile", "Recommended Fabric SKU KPI", "Smoothed Minimum SKU"],
        ["CapacityProfile", "Required CUs (Optimized) KPI", "Smoothed Min CUs"],
        ["CapacityProfile", "Required CUs (Balanced) KPI", "Balanced CUs"],
        ["CapacityProfile", "Required CUs (Peak) KPI", "Peak CUs"],
        ["CapacityProfile", "UBS 1-Year RI Monthly KPI", "Fabric 1-Year / Month"],
        ["CapacityProfile", "UBS PAYG Monthly KPI", "Fabric PAYG / Month"],
      ]),
      scatter(
        "cap-scatter",
        "Workflow compute footprint (Active Steps vs. Est. CU-Seconds / Run)",
        24,
        228,
        604,
        236,
        column("WorkflowAssessment", "WorkflowPath"),
        measure("CapacityProfile", "Total Active Steps"),
        measure("CapacityProfile", "Est CU-Seconds / Run"),
        column("WorkflowAssessment", "RecommendedTarget"),
      ),
      chart(
        "cap-target-units",
        "Est. CU-Seconds / Run by implementation route",
        "barChart",
        652,
        228,
        604,
        236,
        "WorkflowAssessment",
        "RecommendedTarget",
        measure("CapacityProfile", "Est CU-Seconds / Run"),
        undefined,
        undefined,
        descendingMeasureSort("CapacityProfile", "Est CU-Seconds / Run"),
      ),
      table(
        "cap-table",
        24,
        480,
        1232,
        220,
        "Workflow Fabric capacity & CU sizing",
        [
          column("WorkflowAssessment", "WorkflowPath", "Workflow", 280),
          column("CapacityProfile", "TargetComponents", "Fabric Components", 230),
          measure("CapacityProfile", "Est CU-Seconds / Run", "Est. CU-Sec / Run", 125),
          measure("CapacityProfile", "Est Monthly CU-Hours", "Monthly CU-Hours", 125),
          column("CapacityProfile", "ComplexityUnits", "Complexity Units", 120),
          column("CapacityProfile", "TotalSteps", "Active Steps", 100),
          column("CapacityProfile", "HeavySteps", "Heavy Steps", 100),
          column("CapacityProfile", "DestCount", "Outputs", 90),
        ],
        undefined,
        descendingMeasureSort("CapacityProfile", "Est CU-Seconds / Run"),
      ),
    ],
  },
  {
    key: "history",
    name: "Run History",
    visuals: [
      title(
        "hist-title",
        "Assessment Run History",
        "Compare volume, native automation readiness, and complexity across retained Alteryx & Informatica runs",
      ),
      slicer("hist-run", 696, 12, 316, "AssessmentRun", "RunLabel", "Assessment run"),
      slicer("hist-source", 1028, 12, 228, "WorkflowAssessment", "SourcePlatform", "Source platform"),
      cards("hist-kpis", 24, 96, 1232, [
        ["WorkflowAssessment", "Assessed Assets KPI", "Assessed Workflows"],
        ["WorkflowAssessment", "Native-Ready % KPI", "Native-Ready %"],
        ["WorkflowAssessment", "High Complexity KPI", "High Complexity"],
        ["WorkflowAssessment", "Average Complexity Score", "Avg Complexity"],
      ]),
      chart(
        "hist-volume",
        "Assessed workflows by run",
        "columnChart",
        24,
        228,
        604,
        232,
        "AssessmentRun",
        "RunLabel",
        measure("WorkflowAssessment", "Assessed Assets"),
      ),
      lineWithSecondary(
        "hist-trend",
        "Native-ready % & average complexity by run",
        652,
        228,
        604,
        232,
        column("AssessmentRun", "RunLabel"),
        measure("WorkflowAssessment", "Native-Ready %"),
        measure("WorkflowAssessment", "Average Complexity Score"),
      ),
      table("hist-ledger", 24, 476, 1232, 224, "Assessment execution ledger", [
        column("AssessmentRun", "RunLabel"),
        column("AssessmentRun", "Status"),
        column("AssessmentRun", "RulesVersion"),
        column("AssessmentRun", "IsLatestCompletedRun"),
        measure("WorkflowAssessment", "Assessed Assets"),
        measure("WorkflowAssessment", "Native-Ready %"),
        measure("WorkflowAssessment", "High Complexity Assets"),
        measure("CapacityProfile", "Recommended Fabric SKU", "Min SKU"),
      ]),
    ],
  },
];

const databricksPageDefinitions = [
  {
    key: "databricks",
    name: "Databricks Capacity",
    visuals: [
      title(
        "dbx-title",
        "Databricks Capacity & Cost Comparison",
        "Observed-period Fabric Spark F-SKU sizing, concurrency/energy demand, VM catalog coverage, and compute pricing",
      ),
      slicer("dbx-run", 696, 12, 200, "AssessmentRun", "RunLabel", "Assessment run"),
      slicer("dbx-source", 908, 12, 180, "SourceCapacity", "SourcePath", "Workbook"),
      slicer("dbx-status", 1100, 12, 156, "SourceCapacity", "Status", "Status"),
      cards("dbx-kpis", 24, 96, 1232, [
        ["SourceCapacity", "Recommended Source SKU KPI", "Smoothed Minimum SKU"],
        ["SourceCapacity", "Included Source Runs KPI", "Included Runs"],
        ["SourceCapacity", "Valid Source Run Rate % KPI", "Valid Run Rate"],
        ["SourceCapacity", "Observed Spark CU-Hours KPI", "Observed Spark CU-h"],
        ["SourceCapacity", "Fabric 1Y RI Monthly (Source) KPI", "Fabric 1Y RI / Month"],
        ["SourceCapacity", "Databricks Observed 1Y Cost KPI", "Databricks 1Y (Obs.)"],
      ]),
      chart(
        "dbx-cu-demand",
        "Spark CU demand profile by workbook (Smoothed Min, Balanced, Peak & Max Envelope)",
        "clusteredBarChart",
        24,
        228,
        604,
        232,
        "SourceCapacity",
        "SourcePath",
        [
          measure("SourceCapacity", "Optimized Source CUs", "Smoothed Min CUs"),
          measure("SourceCapacity", "Balanced Source CUs", "Balanced CUs"),
          measure("SourceCapacity", "Peak Average CUs", "Peak Avg CUs"),
          measure("SourceCapacity", "Peak Maximum CUs", "Max Envelope CUs"),
        ],
        undefined,
        undefined,
        descendingMeasureSort("SourceCapacity", "Peak Average CUs"),
      ),
      chart(
        "dbx-cost-comparison",
        "Compute cost comparison: Fabric monthly vs. Databricks observed (USD)",
        "clusteredBarChart",
        652,
        228,
        604,
        232,
        "SourceCapacity",
        "SourcePath",
        [
          measure("SourceCapacity", "Fabric 1Y RI Monthly (Source)", "Fabric 1Y RI / mo"),
          measure("SourceCapacity", "Fabric PAYG Monthly (Source)", "Fabric PAYG / mo"),
          measure("SourceCapacity", "Databricks Observed PAYG Cost", "DBX PAYG (obs.)"),
          measure("SourceCapacity", "Databricks Observed 1Y Cost", "DBX 1Y (obs.)"),
          measure("SourceCapacity", "Databricks Observed 3Y Cost", "DBX 3Y (obs.)"),
        ],
        undefined,
        undefined,
        descendingMeasureSort("SourceCapacity", "Fabric 1Y RI Monthly (Source)"),
      ),
      table(
        "dbx-summary",
        24,
        476,
        1232,
        224,
        "Databricks sizing, demand, pricing & VM catalog register",
        [
          column("SourceCapacity", "SourcePath", "Workbook", 136),
          column("SourceCapacity", "StatusDetail", "Status & exclusions", 156),
          column("SourceCapacity", "RecommendedTier", "Min SKU", 62),
          column("SourceCapacity", "BalancedTier", "Bal.", 52),
          column("SourceCapacity", "PeakTier", "Peak", 52),
          column("SourceCapacity", "BaseFitTier", "Base", 52),
          measure("SourceCapacity", "Optimized Source CUs", "Min CUs", 68),
          measure("SourceCapacity", "Worst Rolling 24h CU-Hours", "24h CU-h", 78),
          measure("SourceCapacity", "Reported Source DBUs", "DBUs", 68),
          measure("SourceCapacity", "Observed Scheduled Hours", "Sched. h", 66),
          column("SourceCapacity", "PricingIncluded", "Pricing", 58),
          measure("SourceCapacity", "Unpriced Valid Runs", "Unpriced", 62),
          column("SourceCapacity", "PricingUnmappedSkus", "Unpriced SKUs", 142),
          column("SourceCapacity", "VmMappingMethod", "VM catalog", 146),
        ],
        undefined,
        descendingMeasureSort("SourceCapacity", "Optimized Source CUs"),
      ),
    ],
  },
  {
    key: "databricks-quality",
    name: "Databricks Data Quality",
    visuals: [
      title(
        "dq-title",
        "Databricks Data Quality & Excluded Rows",
        "Auto-excluded invalid rows, ignored incomplete rows, exclusion root causes, and source-row remediation register",
      ),
      slicer("dq-run", 696, 12, 200, "AssessmentRun", "RunLabel", "Assessment run"),
      slicer("dq-source", 908, 12, 170, "SourceCapacity", "SourcePath", "Workbook"),
      slicer("dq-sku", 1090, 12, 166, "SourceCapacityExcluded", "DriverNodeType", "VM SKU"),
      cards("dq-kpis", 24, 96, 1232, [
        ["SourceCapacity", "Included Source Runs KPI", "Included Runs"],
        ["SourceCapacity", "Invalid Source Runs KPI", "Invalid Auto-Excluded"],
        ["SourceCapacity", "Incomplete Source Runs KPI", "Incomplete Ignored"],
        ["SourceCapacity", "Manually Excluded Runs KPI", "Manually Excluded"],
        ["SourceCapacity", "Valid Source Run Rate % KPI", "Valid Run Rate"],
        ["SourceCapacity", "Unpriced Valid Runs KPI", "Unpriced Valid Runs"],
      ]),
      chart(
        "dq-excluded-reasons",
        "Auto-excluded invalid rows by validation reason",
        "barChart",
        24,
        228,
        604,
        228,
        "SourceCapacityExcluded",
        "Reason",
        measure("SourceCapacityExcluded", "Excluded Invalid Row Details"),
        undefined,
        undefined,
        descendingMeasureSort("SourceCapacityExcluded", "Excluded Invalid Row Details"),
      ),
      chart(
        "dq-excluded-skus",
        "Auto-excluded invalid rows by driver VM node type",
        "barChart",
        652,
        228,
        604,
        228,
        "SourceCapacityExcluded",
        "DriverNodeType",
        measure("SourceCapacityExcluded", "Excluded Invalid Row Details"),
        undefined,
        undefined,
        descendingMeasureSort("SourceCapacityExcluded", "Excluded Invalid Row Details"),
      ),
      table(
        "dq-excluded-table",
        24,
        472,
        1232,
        228,
        "Excluded invalid rows (auto-excluded from all Fabric & Databricks calculations)",
        [
          column("SourceCapacityExcluded", "SourcePath", "Workbook", 118),
          column("SourceCapacityExcluded", "SourceRow", "Row", 48),
          column("SourceCapacityExcluded", "AssetName", "job_name", 130),
          column("SourceCapacityExcluded", "Status", "Status", 134),
          column("SourceCapacityExcluded", "Reason", "Reason / action", 254),
          column("SourceCapacityExcluded", "DriverNodeType", "driver_node_type", 144),
          column("SourceCapacityExcluded", "StartTime", "start_time", 110),
          column("SourceCapacityExcluded", "EndTime", "end_time", 110),
          column("SourceCapacityExcluded", "MaxWorkers", "max_w", 46),
          column("SourceCapacityExcluded", "AvgWorkers", "avg_w", 46),
          column("SourceCapacityExcluded", "DBUs", "dbus", 46),
          column("SourceCapacityExcluded", "CostUsd", "cost_usd", 46),
        ],
      ),
    ],
  },
  {
    key: "databricks-history",
    name: "Databricks Run History",
    visuals: [
      title(
        "dbx-hist-title",
        "Databricks Assessment Run History",
        "Compare included runs, excluded invalid rows, Spark CU-hours, and compute pricing across retained Databricks assessments",
      ),
      slicer("dbx-hist-run", 696, 12, 316, "AssessmentRun", "RunLabel", "Assessment run"),
      slicer("dbx-hist-source", 1028, 12, 228, "SourceCapacity", "SourcePath", "Workbook"),
      cards("dbx-hist-kpis", 24, 96, 1232, [
        ["SourceCapacity", "Recommended Source SKU KPI", "Smoothed Minimum SKU"],
        ["SourceCapacity", "Included Source Runs KPI", "Included Runs"],
        ["SourceCapacity", "Invalid Source Runs KPI", "Invalid Auto-Excluded"],
        ["SourceCapacity", "Observed Spark CU-Hours KPI", "Observed Spark CU-h"],
        ["SourceCapacity", "Reported Source DBUs KPI", "Reported DBUs"],
      ]),
      chart(
        "dbx-hist-runs",
        "Included vs. invalid Databricks runs by assessment run",
        "clusteredColumnChart",
        24,
        228,
        604,
        232,
        "AssessmentRun",
        "RunLabel",
        [
          measure("SourceCapacity", "Included Source Runs", "Included Runs"),
          measure("SourceCapacity", "Invalid Source Runs", "Invalid Auto-Excluded"),
        ],
      ),
      chart(
        "dbx-hist-cuh",
        "Observed Spark CU-hours by assessment run",
        "columnChart",
        652,
        228,
        604,
        232,
        "AssessmentRun",
        "RunLabel",
        measure("SourceCapacity", "Observed Spark CU-Hours", "Observed Spark CU-h"),
      ),
      table("dbx-hist-ledger", 24, 476, 1232, 224, "Databricks assessment execution ledger", [
        column("AssessmentRun", "RunLabel", "Assessment run", 160),
        column("SourceCapacity", "SourcePath", "Workbook", 160),
        column("AssessmentRun", "IsLatestCompletedRun", "Latest", 64),
        column("SourceCapacity", "RecommendedTier", "Min SKU", 72),
        measure("SourceCapacity", "Included Source Runs", "Included", 76),
        measure("SourceCapacity", "Invalid Source Runs", "Invalid", 72),
        measure("SourceCapacity", "Valid Source Run Rate %", "Valid %", 76),
        measure("SourceCapacity", "Observed Spark CU-Hours", "Spark CU-h", 96),
        measure("SourceCapacity", "Fabric 1Y RI Monthly (Source)", "Fabric 1Y / mo", 110),
        measure("SourceCapacity", "Databricks Observed 1Y Cost", "DBX 1Y (obs.)", 110),
      ]),
    ],
  },
];

function id(value) {
  return createHash("sha1").update(value).digest("hex").slice(0, 20);
}

function literal(value) {
  return { expr: { Literal: { Value: value } } };
}

function column(tableName, property, displayName, width) {
  return {
    field: {
      Column: {
        Expression: { SourceRef: { Entity: tableName } },
        Property: property,
      },
    },
    queryRef: `${tableName}.${property}`,
    nativeQueryRef: property,
    ...(displayName ? { displayName } : {}),
    ...(width ? { _width: width } : {}),
  };
}

function measure(tableName, property, displayName, width) {
  return {
    field: {
      Measure: {
        Expression: { SourceRef: { Entity: tableName } },
        Property: property,
      },
    },
    queryRef: `${tableName}.${property}`,
    nativeQueryRef: property,
    ...(displayName ? { displayName } : {}),
    ...(width ? { _width: width } : {}),
  };
}

function cleanProjections(projections) {
  return projections.map((p) => {
    const copy = { ...p };
    delete copy._width;
    return copy;
  });
}

function baseVisual(key, x, y, width, height, visual, filters) {
  return {
    $schema: visualSchema,
    name: id(key),
    position: { x, y, z: 1000, height, width, tabOrder: 1000 },
    visual,
    ...(filters ? { filterConfig: { filters } } : {}),
  };
}

function title(key, heading, subtitle) {
  return baseVisual(key, 24, 12, 656, 68, {
    visualType: "textbox",
    objects: {
      general: [
        {
          properties: {
            paragraphs: [
              {
                textRuns: [
                  {
                    value: heading,
                    textStyle: {
                      fontFamily: "Aptos Display",
                      fontSize: "20px",
                      fontWeight: "bold",
                      color: "#1F1F1F",
                    },
                  },
                ],
                horizontalTextAlignment: "left",
              },
              {
                textRuns: [
                  {
                    value: subtitle,
                    textStyle: {
                      fontFamily: "Aptos",
                      fontSize: "11px",
                      color: "#5B5B5B",
                    },
                  },
                ],
                horizontalTextAlignment: "left",
              },
            ],
          },
        },
      ],
    },
    visualContainerObjects: {
      background: [{ properties: { show: literal("false") } }],
      border: [{ properties: { show: literal("false") } }],
      padding: [
        {
          properties: {
            top: literal("0D"),
            bottom: literal("0D"),
            left: literal("0D"),
            right: literal("0D"),
          },
        },
      ],
    },
  });
}

function slicer(key, x, y, width, tableName, property, displayName) {
  return baseVisual(key, x, y, width, 76, {
    visualType: "slicer",
    query: {
      queryState: {
        Values: { projections: [column(tableName, property)] },
      },
    },
    objects: {
      data: [{ properties: { mode: literal("'Dropdown'") } }],
      header: [
        {
          properties: {
            show: literal("true"),
            text: literal(`'${displayName}'`),
          },
        },
      ],
    },
    visualContainerObjects: {
      padding: [
        {
          properties: {
            top: literal("4D"),
            bottom: literal("4D"),
            left: literal("8D"),
            right: literal("8D"),
          },
        },
      ],
    },
  });
}

function hierarchySlicer(key, x, y, width, displayName) {
  return baseVisual(key, x, y, width, 76, {
    visualType: "slicer",
    query: {
      queryState: {
        Values: {
          projections: [
            column("WorkflowAssessment", "BusinessDomain", "Business Domain"),
            column("WorkflowAssessment", "BusinessOwner", "Business Owner"),
          ],
        },
      },
    },
    objects: {
      data: [{ properties: { mode: literal("'Dropdown'") } }],
      header: [
        {
          properties: {
            show: literal("true"),
            text: literal(`'${displayName}'`),
          },
        },
      ],
    },
    visualContainerObjects: {
      padding: [
        {
          properties: {
            top: literal("4D"),
            bottom: literal("4D"),
            left: literal("8D"),
            right: literal("8D"),
          },
        },
      ],
    },
  });
}

function cards(key, x, y, width, fields) {
  return baseVisual(key, x, y, width, 116, {
    visualType: "cardVisual",
    query: {
      queryState: {
        Data: {
          projections: fields.map(([tableName, property, displayName]) =>
            measure(tableName, property, displayName),
          ),
        },
      },
    },
    objects: {
      value: [{ properties: { fontSize: literal("22D") }, selector: { id: "default" } }],
      label: [{ properties: { fontSize: literal("10D") }, selector: { id: "default" } }],
      padding: [{ properties: { paddingUniform: literal("8D") }, selector: { id: "default" } }],
      layout: [
        {
          properties: {
            columnCount: literal(`${fields.length}D`),
            rowCount: literal("1D"),
            maxTiles: literal(`${fields.length}D`),
            autoGrid: literal("true"),
            paddingUniform: literal("0D"),
          },
          selector: { id: "default" },
        },
      ],
    },
  });
}

function chartTitle(titleText) {
  return {
    title: [
      {
        properties: {
          show: literal("true"),
          text: literal(`'${titleText}'`),
          heading: literal("'Heading3'"),
          titleWrap: literal("true"),
          fontSize: literal("12D"),
          bold: literal("true"),
        },
      },
    ],
    subTitle: [
      {
        properties: {
          show: literal("false"),
        },
      },
    ],
  };
}

function descendingMeasureSort(tableName, property) {
  return {
    sort: [
      {
        field: {
          Measure: {
            Expression: { SourceRef: { Entity: tableName } },
            Property: property,
          },
        },
        direction: "Descending",
      },
    ],
  };
}

function descendingColumnSort(tableName, property) {
  return {
    sort: [
      {
        field: {
          Column: {
            Expression: { SourceRef: { Entity: tableName } },
            Property: property,
          },
        },
        direction: "Descending",
      },
    ],
  };
}

function chart(key, titleText, visualType, x, y, width, height, categoryTable, categoryProperty, value, series, filters, sortDefinition) {
  const yProjections = Array.isArray(value) ? value : [value];
  const queryState = {
    Category: { projections: [{ ...column(categoryTable, categoryProperty), active: true }] },
    Y: { projections: yProjections },
  };
  if (series) {
    queryState.Series = { projections: [series] };
  }
  const objects = {
    categoryAxis: [
      {
        properties: {
          maxMarginFactor: literal("45D"),
          fontSize: literal("10D"),
        },
      },
    ],
    labels: [
      {
        properties: {
          show: literal("true"),
        },
      },
    ],
  };
  if (series || yProjections.length > 1) {
    objects.legend = [
      {
        properties: {
          show: literal("true"),
          position: literal("'Top'"),
        },
      },
    ];
  }
  return baseVisual(
    key,
    x,
    y,
    width,
    height,
    {
      visualType,
      query: {
        queryState,
        ...(sortDefinition ? { sortDefinition } : {}),
      },
      objects,
      visualContainerObjects: chartTitle(titleText),
    },
    filters,
  );
}

function lineWithSecondary(key, titleText, x, y, width, height, categoryField, primaryMeasure, secondaryMeasure) {
  return baseVisual(key, x, y, width, height, {
    visualType: "lineChart",
    query: {
      queryState: {
        Category: { projections: [{ ...categoryField, active: true }] },
        Y: { projections: [primaryMeasure] },
        Y2: { projections: [secondaryMeasure] },
      },
    },
    objects: {
      categoryAxis: [
        {
          properties: {
            maxMarginFactor: literal("40D"),
            fontSize: literal("10D"),
          },
        },
      ],
      legend: [
        {
          properties: {
            show: literal("true"),
            position: literal("'Top'"),
          },
        },
      ],
      labels: [
        {
          properties: {
            show: literal("true"),
          },
        },
      ],
    },
    visualContainerObjects: chartTitle(titleText),
  });
}

function scatter(key, titleText, x, y, width, height, categoryField, xMeasure, yMeasure, seriesField) {
  return baseVisual(key, x, y, width, height, {
    visualType: "scatterChart",
    query: {
      queryState: {
        Category: { projections: [{ ...categoryField, active: true }] },
        Series: { projections: [seriesField] },
        X: { projections: [xMeasure] },
        Y: { projections: [yMeasure] },
      },
    },
    objects: {
      bubbles: [
        {
          properties: {
            bubbleSize: literal("12D"),
          },
        },
      ],
      legend: [
        {
          properties: {
            show: literal("true"),
            position: literal("'Top'"),
          },
        },
      ],
    },
    visualContainerObjects: chartTitle(titleText),
  });
}

function matrix(key, titleText, x, y, width, height, rows, columns, values) {
  const queryState = {
    Rows: { projections: rows },
    Values: { projections: values },
  };
  if (columns.length > 0) {
    queryState.Columns = { projections: columns };
  }
  return baseVisual(key, x, y, width, height, {
    visualType: "pivotTable",
    query: { queryState },
    objects: {
      columnHeaders: [
        {
          properties: {
            columnAdjustment: literal("'growToFit'"),
            autoSizeColumnWidth: literal("true"),
          },
        },
      ],
      values: [
        {
          properties: {
            wordWrap: literal("true"),
          },
        },
      ],
    },
    visualContainerObjects: chartTitle(titleText),
  });
}

function table(key, x, y, width, height, titleText, projections, filters, sortDefinition) {
  const hasWidths = projections.some((p) => typeof p._width === "number");
  const columnWidth = projections
    .filter((p) => typeof p._width === "number")
    .map((p) => ({
      properties: { value: { expr: { Literal: { Value: `${p._width}D` } } } },
      selector: { metadata: p.queryRef },
    }));
  return baseVisual(
    key,
    x,
    y,
    width,
    height,
    {
      visualType: "tableEx",
      query: {
        queryState: {
          Values: { projections: cleanProjections(projections) },
        },
        ...(sortDefinition ? { sortDefinition } : {}),
      },
      objects: {
        columnHeaders: [
          {
            properties: {
              columnAdjustment: literal(hasWidths ? "'fixedWidth'" : "'growToFit'"),
              autoSizeColumnWidth: literal(hasWidths ? "false" : "true"),
            },
          },
        ],
        ...(columnWidth.length > 0 ? { columnWidth } : {}),
        values: [
          {
            properties: {
              wordWrap: literal("true"),
            },
          },
        ],
      },
      visualContainerObjects: chartTitle(titleText),
    },
    filters,
  );
}

function categoricalFilter(tableName, property, allowedValues, scopeKey) {
  return {
    name: `Filter${id(scopeKey)}`,
    field: {
      Column: {
        Expression: { SourceRef: { Entity: tableName } },
        Property: property,
      },
    },
    type: "Categorical",
    filter: {
      Version: 2,
      From: [{ Name: "t", Entity: tableName, Type: 0 }],
      Where: [
        {
          Condition: {
            In: {
              Expressions: [
                {
                  Column: {
                    Expression: { SourceRef: { Source: "t" } },
                    Property: property,
                  },
                },
              ],
              Values: allowedValues.map((v) => [{ Literal: { Value: `'${v}'` } }]),
            },
          },
        },
      ],
    },
    howCreated: "User",
    isHiddenInViewMode: false,
    isLockedInViewMode: false,
  };
}

function notInCategoricalFilter(tableName, property, excludedValues, scopeKey) {
  return {
    name: `Filter${id(scopeKey)}`,
    field: {
      Column: {
        Expression: { SourceRef: { Entity: tableName } },
        Property: property,
      },
    },
    type: "Categorical",
    filter: {
      Version: 2,
      From: [{ Name: "t", Entity: tableName, Type: 0 }],
      Where: [
        {
          Condition: {
            Not: {
              Expression: {
                In: {
                  Expressions: [
                    {
                      Column: {
                        Expression: { SourceRef: { Source: "t" } },
                        Property: property,
                      },
                    },
                  ],
                  Values: excludedValues.map((v) => [{ Literal: { Value: `'${v}'` } }]),
                },
              },
            },
          },
        },
      ],
    },
    howCreated: "User",
    isHiddenInViewMode: false,
    isLockedInViewMode: false,
  };
}

async function writeJson(filePath, value) {
  await mkdir(path.dirname(filePath), { recursive: true });
  await writeFile(filePath, `${JSON.stringify(value, null, 2)}\n`, "utf8");
}

async function generateReport({
  reportDir,
  templateDir,
  displayName,
  logicalId,
  pageDefinitions,
  reportFilters,
  force,
}) {
  const definitionDir = path.join(reportDir, "definition");
  const pagesDir = path.join(definitionDir, "pages");

  if (reportDir !== templateDir) {
    const outputExists = await access(reportDir)
      .then(() => true)
      .catch(() => false);
    if (outputExists && !force) {
      throw new Error(`Output report directory already exists: ${reportDir}`);
    }
    if (outputExists) {
      await rm(reportDir, { recursive: true, force: true });
    }
    await cp(templateDir, reportDir, {
      recursive: true,
      filter: (entryPath) => {
        const normalized = entryPath.replaceAll("\\", "/");
        return !normalized.endsWith("/.pbi") && !normalized.includes("/.pbi/");
      },
    });
  }

  const platformPath = path.join(reportDir, ".platform");
  const platform = JSON.parse(await readFile(platformPath, "utf8"));
  platform.metadata.displayName = displayName;
  if (logicalId) {
    platform.config.logicalId = logicalId;
  }
  await writeJson(platformPath, platform);

  const pagesJsonPath = path.join(pagesDir, "pages.json");
  const existingPages = await readFile(pagesJsonPath, "utf8")
    .then((text) => JSON.parse(text))
    .catch(() => ({ pageOrder: [] }));
  for (const oldPageId of existingPages.pageOrder ?? []) {
    await rm(path.join(pagesDir, oldPageId), { recursive: true, force: true });
  }

  const pageOrder = [];
  for (const pageDefinition of pageDefinitions) {
    const pageId = id(`page-${pageDefinition.key}`);
    pageOrder.push(pageId);
    const pageDir = path.join(pagesDir, pageId);
    await rm(pageDir, { recursive: true, force: true });
    await writeJson(path.join(pageDir, "page.json"), {
      $schema: pageSchema,
      name: pageId,
      displayName: pageDefinition.name,
      displayOption: "FitToPage",
      height: 720,
      width: 1280,
    });
    const seenVisuals = new Set();
    for (const visual of pageDefinition.visuals) {
      if (seenVisuals.has(visual.name)) {
        throw new Error(`Duplicate visual id '${visual.name}' on page '${pageDefinition.key}'.`);
      }
      seenVisuals.add(visual.name);
      await writeJson(path.join(pageDir, "visuals", visual.name, "visual.json"), visual);
    }
  }

  await writeJson(pagesJsonPath, {
    $schema:
      "https://developer.microsoft.com/json-schemas/fabric/item/report/definition/pagesMetadata/1.1.0/schema.json",
    pageOrder,
    activePageName: pageOrder[0],
  });

  const reportPath = path.join(definitionDir, "report.json");
  const report = JSON.parse(await readFile(reportPath, "utf8"));
  if (reportFilters && reportFilters.length > 0) {
    report.filterConfig = { filters: reportFilters };
  } else {
    delete report.filterConfig;
  }
  await writeJson(reportPath, report);

  console.log(`Generated ${pageDefinitions.length} PBIR pages in ${reportDir}`);
}

const reportTarget = options.report ?? (options.outDir ? "etl" : "all");
if (!["etl", "databricks", "all"].includes(reportTarget)) {
  throw new Error(`Unsupported --report value: ${reportTarget} (expected etl, databricks, or all)`);
}
if (reportTarget === "all" && options.outDir) {
  throw new Error("--out-dir cannot be combined with --report all; specify --report etl or --report databricks.");
}

if (reportTarget === "etl" || reportTarget === "all") {
  await generateReport({
    reportDir: options.outDir ? path.resolve(options.outDir) : etlSourceReportDir,
    templateDir: etlSourceReportDir,
    displayName: "ETL Migration Assessment",
    logicalId: "6c7622e6-faad-465d-bb21-f38f2badb136",
    pageDefinitions: etlPageDefinitions,
    reportFilters: [
      notInCategoricalFilter(
        "WorkflowAssessment",
        "SourcePlatform",
        ["databricks"],
        "etl-exclude-databricks",
      ),
    ],
    force: options.force,
  });
}

if (reportTarget === "databricks" || reportTarget === "all") {
  await generateReport({
    reportDir: options.outDir ? path.resolve(options.outDir) : databricksSourceReportDir,
    templateDir: etlSourceReportDir,
    displayName: "Databricks Migration Assessment",
    logicalId: "a8e4c1d9-5b72-4f38-9c61-2d8a7e4f1b09",
    pageDefinitions: databricksPageDefinitions,
    reportFilters: [],
    force: options.outDir ? options.force : true,
  });
}

function parseOptions(args) {
  const result = { force: false };
  for (let index = 0; index < args.length; index += 1) {
    const name = args[index];
    if (name === "--force") {
      result.force = true;
      continue;
    }
    const value = args[index + 1];
    if (value === undefined) {
      throw new Error(`Unsupported argument near ${name ?? "<end>"}`);
    }
    if (name === "--out-dir") {
      result.outDir = value;
      index += 1;
    } else if (name === "--report") {
      result.report = value;
      index += 1;
    } else {
      throw new Error(`Unsupported argument near ${name ?? "<end>"}`);
    }
  }
  return result;
}
