# wf_TGT_Account_Users_Details_Offboard Fabric workflow bundle

Source workflow: `Export/wf_TGT_Account_Users_Details_Offboard.XML!AMP/wf_TGT_Account_Users_Details_Offboard`

Generation status: `native_ready`

> [!IMPORTANT]
> Independent semantic validation remains required. Generated definitions
> can be structurally deployable while source connections, destinations,
> credentials, schemas, and business parity still require configuration.

## Bundle contents

| File | Purpose |
| --- | --- |
| `dataflow-diagnostics.json` | Compiler blockers that require implementation. |
| `dataflow-manifest.json` | Generated candidate status, bindings, and diagnostics. |
| `notebook-content.ipynb` | Documented Fabric PySpark notebook. |
| `notebook-create-item.json` | Fabric REST create-item request for the Notebook. |
| `notebook-manifest.json` | Generated candidate status, bindings, and diagnostics. |
| `notebook.platform.json` | Notebook Fabric item metadata. |
| `pipeline-diagnostics.json` | Compiler blockers that require implementation. |
| `pipeline-manifest.json` | Generated candidate status, bindings, and diagnostics. |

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

#### Fabric Notebook

1. In the target workspace, select **Import** > **Notebook** > **From this computer** and upload `notebook-content.ipynb`.
2. Open the imported Notebook and attach your target **Lakehouse** if reading or writing Lakehouse `Files/` or Delta tables.
3. Review the parameter cell and populate `source_paths` (plus any `transform_bindings` or `workflow_vars` required by the workflow).
4. Select **Run all** (or run cell-by-cell) and validate the displayed outputs.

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
# Create the item described by notebook-create-item.json
az rest --method post `
  --resource "https://api.fabric.microsoft.com" `
  --url "https://api.fabric.microsoft.com/v1/workspaces/$WorkspaceId/items" `
  --headers "Content-Type=application/json" `
  --body "@notebook-create-item.json"

```


## Post-deployment verification

1. Open each created item in the Fabric workspace.
2. Configure and test source connections and destination bindings.
3. Run source previews before the first full execution.
4. Compare schemas, row counts, null behavior, and business calculations
   with the source workflow.
5. Promote only after independent parity and operational validation.

## Compiler diagnostics

- No compiler diagnostics were recorded.
