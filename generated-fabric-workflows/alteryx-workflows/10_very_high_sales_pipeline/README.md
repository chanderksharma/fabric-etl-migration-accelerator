# 10_very_high_sales_pipeline Fabric workflow bundle

Source workflow: `alteryx-workflows\10_very_high_sales_pipeline.yxmd`

Generation status: `native_ready`

> [!IMPORTANT]
> Independent semantic validation remains required. Generated definitions
> can be structurally deployable while source connections, destinations,
> credentials, schemas, and business parity still require configuration.

## Bundle contents

| File | Purpose |
| --- | --- |
| `dataflow-create-item.json` | Fabric REST create-item request for the Dataflow. |
| `dataflow-manifest.json` | Generated candidate status, bindings, and diagnostics. |
| `dataflow-mashup.pq` | Power Query M transformations. |
| `dataflow-queryMetadata.json` | Dataflow queries, groups, loads, and connections. |
| `dataflow.platform.json` | Dataflow Fabric item metadata. |
| `deployment-bundle.json` | Deployment order and item dependencies. |
| `notebook-content.ipynb` | Documented Fabric PySpark notebook. |
| `notebook-create-item.json` | Fabric REST create-item request for the Notebook. |
| `notebook-manifest.json` | Generated candidate status, bindings, and diagnostics. |
| `notebook.platform.json` | Notebook Fabric item metadata. |
| `pipeline-content.json` | Fabric Data Pipeline activity definition. |
| `pipeline-create-item.json` | Fabric REST create-item request for the pipeline. |
| `pipeline-diagnostics.json` | Compiler blockers that require implementation. |
| `pipeline-manifest.json` | Generated candidate status, bindings, and diagnostics. |
| `pipeline.platform.json` | Pipeline Fabric item metadata. |

## Manual deployment

### Prerequisites

- A Microsoft Fabric workspace on active capacity.
- Contributor or higher permission on the target workspace.
- Permission to create the included Fabric item types.
- Approved source connections and destination items.
- PowerShell 7 and Azure CLI (required only for Option B REST API deployment).

### Option A: Deploy via Microsoft Fabric portal (UI)

Sign in at <https://app.fabric.microsoft.com> and open your target
workspace on active Fabric capacity (Contributor or higher). Deploy
items in Dataflow Gen2, Fabric Notebook, then Data Pipeline order when
multiple item types are included.

#### Dataflow Gen2

1. In the target workspace, select **+ New item** and choose **Dataflow Gen2**.
2. Name the Dataflow using the display name in `dataflow.platform.json`.
3. Select **Get data** > **Blank query** (or **Home** > **Advanced Editor**) and paste the Power Query M script from `dataflow-mashup.pq`.
   Use `dataflow-queryMetadata.json` to mirror query groups and load settings (for multi-query Dataflows, workspace Git integration or Option B below imports both files directly without manual copy-paste).
4. Replace `SourceBindings` (and `SqlTransformBindings` if present) with your configured Fabric connections, assign a Lakehouse or Warehouse **Data destination** to each loaded query, preview the output, and select **Publish**.

#### Fabric Notebook

1. In the target workspace, select **Import** > **Notebook** > **From this computer** and upload `notebook-content.ipynb`.
2. Open the imported Notebook and attach your target **Lakehouse** if reading or writing Lakehouse `Files/` or Delta tables.
3. Review the parameter cell and populate `source_paths` (plus any `transform_bindings` or `workflow_vars` required by the workflow).
4. Select **Run all** (or run cell-by-cell) and validate the displayed outputs.

#### Data Pipeline

1. Deploy the Dataflow Gen2 and Fabric Notebook item(s) above first so they can be selected in the workspace.
2. In the target workspace, select **+ New item** and choose **Data pipeline**.
3. Name the pipeline using the display name in `pipeline.platform.json`.
4. Recreate the activities and variables defined in `pipeline-content.json` (or use **View** > **Edit JSON code** when available in your workspace, or Option B below to upload the full JSON directly):
   - Add any pipeline variables and **Set variable** activities listed in `pipeline-content.json`.
   - For each Dataflow or Notebook activity, pick the target workspace and created item from the **Settings** dropdown and map any activity parameters.
   - Connect activity **On success** dependencies to match `dependsOn`.
5. Select **Validate**, **Save**, and **Run** to verify orchestration.

### Option B: Deploy via Fabric REST API (Azure CLI)

#### Authenticate and select the workspace

```powershell
az login
$WorkspaceId = "<fabric-workspace-guid>"
```

#### Configure bindings before deployment

Review the decoded definition files before using the request envelopes.
Dataflow source and destination bindings are intentionally unresolved when
workspace connection IDs cannot be inferred. Notebook `source_paths` values
must be completed before execution. If a decoded definition changes, update
the matching Base64 part in its `*-create-item.json` envelope.

#### Create the generated items

Run the following commands from this extracted bundle directory. Create
items in Dataflow, Notebook, then Data Pipeline order when all are present.

```powershell
# Create the item described by dataflow-create-item.json
az rest --method post `
  --resource "https://api.fabric.microsoft.com" `
  --url "https://api.fabric.microsoft.com/v1/workspaces/$WorkspaceId/items" `
  --headers "Content-Type=application/json" `
  --body "@dataflow-create-item.json"

# Create the item described by notebook-create-item.json
az rest --method post `
  --resource "https://api.fabric.microsoft.com" `
  --url "https://api.fabric.microsoft.com/v1/workspaces/$WorkspaceId/items" `
  --headers "Content-Type=application/json" `
  --body "@notebook-create-item.json"

# Create the item described by pipeline-create-item.json
az rest --method post `
  --resource "https://api.fabric.microsoft.com" `
  --url "https://api.fabric.microsoft.com/v1/workspaces/$WorkspaceId/items" `
  --headers "Content-Type=application/json" `
  --body "@pipeline-create-item.json"

```
### Pipeline dependency IDs

Deploy the Dataflow and Notebook first. Capture the returned item IDs, replace
`{{WORKSPACE_ID}}`, `{{DATAFLOW_ITEM_ID}}`, `{{NOTEBOOK_ITEM_ID}}` in
`pipeline-content.json`, then rebuild the `pipeline-content.json` Base64 payload
inside `pipeline-create-item.json` before creating the pipeline.

## Post-deployment verification

1. Open each created item in the Fabric workspace.
2. Configure and test source connections and destination bindings.
3. Run source previews before the first full execution.
4. Compare schemas, row counts, null behavior, and business calculations
   with the source workflow.
5. Promote only after independent parity and operational validation.

## Compiler diagnostics

- No compiler diagnostics were recorded.
