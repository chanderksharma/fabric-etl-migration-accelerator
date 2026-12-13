// Scale-out deployment of the accelerator on Azure Container Apps.
//
//   * one image, two apps: "api" (HTTP only, scaled on concurrent requests) and "worker"
//     (queue only, scaled by a KEDA PostgreSQL rule on queued and running work)
//   * a manual Container Apps job that applies schema migrations ("migrate")
//   * Azure Database for PostgreSQL Flexible Server 16 in a delegated subnet (no public
//     access), Microsoft Entra administrators enabled
//   * a Storage account (no shared keys, no public blob access, VNet-restricted) with a
//     private container for snapshots and publications
//   * a user-assigned managed identity with Storage Blob Data Contributor on that container,
//     Key Vault Secrets User on the vault, and (optionally) AcrPull on the registry
//   * Key Vault references for ACCELERATOR_SESSION_SECRET and ACCELERATOR_DATABASE_URL
//
// No secret values live in this template or its parameters file. Create the Key Vault
// secrets named by sessionSecretName and databaseUrlSecretName before starting revisions;
// see docs/Guides/scale-out-deployment.md.

targetScope = 'resourceGroup'

@description('Azure region for every resource.')
param location string = resourceGroup().location

@minLength(3)
@maxLength(11)
@description('Lowercase letters and digits; prefixes every resource name.')
param namePrefix string

@description('Fully qualified image reference, for example myregistry.azurecr.io/fabric-etl-migration-accelerator:1.0.0.')
param image string

@description('Name of an Azure Container Registry in this resource group to pull from with the managed identity; empty when the image is public.')
param containerRegistryName string = ''

@description('Microsoft Entra issuer that signs user tokens (ACCELERATOR_OIDC_ISSUER).')
param oidcIssuer string

@description('Application ID URI or client ID the API accepts as audience (ACCELERATOR_OIDC_AUDIENCE).')
param oidcAudience string

@description('Object ID of the Microsoft Entra group administering PostgreSQL.')
param postgresEntraAdminObjectId string

@description('Display name of that Microsoft Entra group.')
param postgresEntraAdminName string

@description('Login of the bootstrap password administrator; the application should use its own least-privilege role.')
param postgresAdminLogin string = 'acceleratoradmin'

@secure()
@description('Bootstrap administrator password. Supply at deployment time (never in a parameters file); rotate after creating the application role.')
param postgresAdminPassword string

@description('Key Vault secret holding ACCELERATOR_SESSION_SECRET (32+ random bytes).')
param sessionSecretName string = 'accelerator-session-secret'

@description('Key Vault secret holding ACCELERATOR_DATABASE_URL (postgresql://app-role:...@host:5432/accelerator?sslmode=require).')
param databaseUrlSecretName string = 'accelerator-database-url'

@description('PostgreSQL compute SKU.')
param postgresSku string = 'Standard_D2ds_v5'

@allowed([
  'Disabled'
  'ZoneRedundant'
  'SameZone'
])
param postgresHighAvailability string = 'ZoneRedundant'

@minValue(1)
param apiMinReplicas int = 2

@minValue(1)
param apiMaxReplicas int = 10

@description('Concurrent HTTP requests per API replica before scaling out.')
param apiConcurrentRequests int = 50

@minValue(0)
param workerMinReplicas int = 1

@minValue(1)
param workerMaxReplicas int = 10

@description('Queued plus running runs and generation jobs per worker replica before scaling out.')
param workItemsPerWorker int = 4

@description('Runs and jobs each worker replica executes at once (ACCELERATOR_WORKER_CONCURRENCY).')
param workerConcurrency int = 2

param tags object = {}

var suffix = uniqueString(resourceGroup().id, namePrefix)
var blobContainerName = 'accelerator'
var apiAppName = '${namePrefix}-api'
var roles = {
  storageBlobDataContributor: 'ba92f5b4-2d11-453d-a403-e96b0029c9fe'
  keyVaultSecretsUser: '4633458b-17de-408a-b874-0445c86b69e6'
  acrPull: '7f951dca-4771-4f05-b0d9-0ee3004a3a8b'
}

// --- Identity ---------------------------------------------------------------------------

resource identity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: '${namePrefix}-id'
  location: location
  tags: tags
}

// --- Network ----------------------------------------------------------------------------

resource vnet 'Microsoft.Network/virtualNetworks@2024-01-01' = {
  name: '${namePrefix}-vnet'
  location: location
  tags: tags
  properties: {
    addressSpace: {
      addressPrefixes: [
        '10.40.0.0/16'
      ]
    }
    subnets: [
      {
        name: 'apps'
        properties: {
          addressPrefix: '10.40.0.0/23'
          delegations: [
            {
              name: 'apps'
              properties: {
                serviceName: 'Microsoft.App/environments'
              }
            }
          ]
          serviceEndpoints: [
            {
              service: 'Microsoft.Storage'
            }
          ]
        }
      }
      {
        name: 'postgres'
        properties: {
          addressPrefix: '10.40.2.0/24'
          delegations: [
            {
              name: 'postgres'
              properties: {
                serviceName: 'Microsoft.DBforPostgreSQL/flexibleServers'
              }
            }
          ]
        }
      }
    ]
  }
}

resource postgresDns 'Microsoft.Network/privateDnsZones@2024-06-01' = {
  name: '${namePrefix}.private.postgres.database.azure.com'
  location: 'global'
  tags: tags
}

resource postgresDnsLink 'Microsoft.Network/privateDnsZones/virtualNetworkLinks@2024-06-01' = {
  parent: postgresDns
  name: 'vnet'
  location: 'global'
  properties: {
    registrationEnabled: false
    virtualNetwork: {
      id: vnet.id
    }
  }
}

// --- PostgreSQL (state and queue) --------------------------------------------------------

resource postgres 'Microsoft.DBforPostgreSQL/flexibleServers@2024-08-01' = {
  name: '${namePrefix}-pg-${suffix}'
  location: location
  tags: tags
  sku: {
    name: postgresSku
    tier: 'GeneralPurpose'
  }
  properties: {
    version: '16'
    administratorLogin: postgresAdminLogin
    administratorLoginPassword: postgresAdminPassword
    authConfig: {
      activeDirectoryAuth: 'Enabled'
      // The application connects with a password role until token authentication lands.
      passwordAuth: 'Enabled'
      tenantId: tenant().tenantId
    }
    storage: {
      storageSizeGB: 64
      autoGrow: 'Enabled'
    }
    backup: {
      backupRetentionDays: 14
      geoRedundantBackup: 'Disabled'
    }
    highAvailability: {
      mode: postgresHighAvailability
    }
    network: {
      delegatedSubnetResourceId: '${vnet.id}/subnets/postgres'
      privateDnsZoneArmResourceId: postgresDns.id
      publicNetworkAccess: 'Disabled'
    }
  }
  dependsOn: [
    postgresDnsLink
  ]
}

resource postgresEntraAdmin 'Microsoft.DBforPostgreSQL/flexibleServers/administrators@2024-08-01' = {
  parent: postgres
  name: postgresEntraAdminObjectId
  properties: {
    principalType: 'Group'
    principalName: postgresEntraAdminName
    tenantId: tenant().tenantId
  }
}

resource database 'Microsoft.DBforPostgreSQL/flexibleServers/databases@2024-08-01' = {
  parent: postgres
  name: 'accelerator'
  properties: {
    charset: 'UTF8'
    collation: 'en_US.utf8'
  }
}

// --- Storage (snapshots and publications) ------------------------------------------------

resource storage 'Microsoft.Storage/storageAccounts@2023-05-01' = {
  name: take('${namePrefix}st${suffix}', 24)
  location: location
  tags: tags
  kind: 'StorageV2'
  sku: {
    name: 'Standard_ZRS'
  }
  properties: {
    accessTier: 'Hot'
    allowBlobPublicAccess: false
    allowSharedKeyAccess: false
    defaultToOAuthAuthentication: true
    minimumTlsVersion: 'TLS1_2'
    supportsHttpsTrafficOnly: true
    publicNetworkAccess: 'Enabled'
    networkAcls: {
      defaultAction: 'Deny'
      bypass: 'AzureServices'
      virtualNetworkRules: [
        {
          id: '${vnet.id}/subnets/apps'
          action: 'Allow'
        }
      ]
    }
  }
}

resource blobService 'Microsoft.Storage/storageAccounts/blobServices@2023-05-01' = {
  parent: storage
  name: 'default'
  properties: {
    deleteRetentionPolicy: {
      enabled: true
      days: 7
    }
    containerDeleteRetentionPolicy: {
      enabled: true
      days: 7
    }
  }
}

resource blobContainer 'Microsoft.Storage/storageAccounts/blobServices/containers@2023-05-01' = {
  parent: blobService
  name: blobContainerName
  properties: {
    publicAccess: 'None'
  }
}

resource blobContributor 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: blobContainer
  name: guid(blobContainer.id, identity.id, roles.storageBlobDataContributor)
  properties: {
    principalId: identity.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId(
      'Microsoft.Authorization/roleDefinitions',
      roles.storageBlobDataContributor
    )
  }
}

// --- Key Vault (secret references only) --------------------------------------------------

resource vault 'Microsoft.KeyVault/vaults@2023-07-01' = {
  name: take('${namePrefix}-kv-${suffix}', 24)
  location: location
  tags: tags
  properties: {
    tenantId: tenant().tenantId
    sku: {
      family: 'A'
      name: 'standard'
    }
    enableRbacAuthorization: true
    enableSoftDelete: true
    softDeleteRetentionInDays: 90
    enablePurgeProtection: true
  }
}

resource vaultSecretsUser 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: vault
  name: guid(vault.id, identity.id, roles.keyVaultSecretsUser)
  properties: {
    principalId: identity.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId(
      'Microsoft.Authorization/roleDefinitions',
      roles.keyVaultSecretsUser
    )
  }
}

resource registry 'Microsoft.ContainerRegistry/registries@2023-07-01' existing = if (!empty(containerRegistryName)) {
  name: containerRegistryName
}

resource registryPull 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (!empty(containerRegistryName)) {
  scope: registry
  name: guid(resourceGroup().id, containerRegistryName, identity.id, roles.acrPull)
  properties: {
    principalId: identity.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.acrPull)
  }
}

// --- Container Apps -----------------------------------------------------------------------

resource logs 'Microsoft.OperationalInsights/workspaces@2023-09-01' = {
  name: '${namePrefix}-logs'
  location: location
  tags: tags
  properties: {
    sku: {
      name: 'PerGB2018'
    }
    retentionInDays: 30
  }
}

resource environment 'Microsoft.App/managedEnvironments@2024-03-01' = {
  name: '${namePrefix}-env'
  location: location
  tags: tags
  properties: {
    appLogsConfiguration: {
      destination: 'log-analytics'
      logAnalyticsConfiguration: {
        customerId: logs.properties.customerId
        sharedKey: logs.listKeys().primarySharedKey
      }
    }
    vnetConfiguration: {
      infrastructureSubnetId: '${vnet.id}/subnets/apps'
      internal: false
    }
    workloadProfiles: [
      {
        name: 'Consumption'
        workloadProfileType: 'Consumption'
      }
    ]
    zoneRedundant: true
  }
}

var registries = empty(containerRegistryName)
  ? []
  : [
      {
        server: '${containerRegistryName}.azurecr.io'
        identity: identity.id
      }
    ]

var secrets = [
  {
    name: 'session-secret'
    keyVaultUrl: '${vault.properties.vaultUri}secrets/${sessionSecretName}'
    identity: identity.id
  }
  {
    name: 'database-url'
    keyVaultUrl: '${vault.properties.vaultUri}secrets/${databaseUrlSecretName}'
    identity: identity.id
  }
]

var commonEnv = [
  {
    name: 'ACCELERATOR_STATE_BACKEND'
    value: 'postgres'
  }
  {
    name: 'ACCELERATOR_DATABASE_URL'
    secretRef: 'database-url'
  }
  {
    name: 'ACCELERATOR_OBJECT_BACKEND'
    value: 'azure-blob'
  }
  {
    name: 'ACCELERATOR_BLOB_ACCOUNT_URL'
    value: storage.properties.primaryEndpoints.blob
  }
  {
    name: 'ACCELERATOR_BLOB_CONTAINER'
    value: blobContainerName
  }
  {
    // DefaultAzureCredential selects this user-assigned managed identity.
    name: 'AZURE_CLIENT_ID'
    value: identity.properties.clientId
  }
  {
    name: 'ACCELERATOR_SESSION_SECRET'
    secretRef: 'session-secret'
  }
  {
    name: 'ACCELERATOR_OIDC_ISSUER'
    value: oidcIssuer
  }
  {
    name: 'ACCELERATOR_OIDC_AUDIENCE'
    value: oidcAudience
  }
  {
    name: 'ACCELERATOR_ALLOW_STATIC_TOKEN'
    value: 'false'
  }
  {
    name: 'ACCELERATOR_LOG_FORMAT'
    value: 'json'
  }
  {
    name: 'ACCELERATOR_METRICS'
    value: '1'
  }
]

var identities = {
  type: 'UserAssigned'
  userAssignedIdentities: {
    '${identity.id}': {}
  }
}

resource api 'Microsoft.App/containerApps@2024-03-01' = {
  name: apiAppName
  location: location
  tags: tags
  identity: identities
  properties: {
    environmentId: environment.id
    workloadProfileName: 'Consumption'
    configuration: {
      activeRevisionsMode: 'Single'
      ingress: {
        external: true
        targetPort: 8050
        transport: 'auto'
        allowInsecure: false
      }
      registries: registries
      secrets: secrets
    }
    template: {
      containers: [
        {
          name: 'api'
          image: image
          args: [
            'api'
          ]
          resources: {
            cpu: json('1.0')
            memory: '2Gi'
          }
          env: concat(commonEnv, [
            {
              name: 'ACCELERATOR_ROLE'
              value: 'api'
            }
            {
              name: 'ACCELERATOR_ALLOWED_HOSTS'
              value: '${apiAppName}.${environment.properties.defaultDomain},localhost'
            }
            {
              // Container Apps ingress terminates TLS in front of every replica.
              name: 'FORWARDED_ALLOW_IPS'
              value: '*'
            }
          ])
          probes: [
            {
              type: 'Liveness'
              httpGet: {
                path: '/livez'
                port: 8050
                httpHeaders: [
                  {
                    name: 'Host'
                    value: 'localhost'
                  }
                ]
              }
              periodSeconds: 15
            }
            {
              type: 'Readiness'
              httpGet: {
                path: '/readyz'
                port: 8050
                httpHeaders: [
                  {
                    name: 'Host'
                    value: 'localhost'
                  }
                ]
              }
              periodSeconds: 10
              failureThreshold: 3
            }
          ]
        }
      ]
      scale: {
        minReplicas: apiMinReplicas
        maxReplicas: apiMaxReplicas
        rules: [
          {
            name: 'http-concurrency'
            http: {
              metadata: {
                concurrentRequests: string(apiConcurrentRequests)
              }
            }
          }
        ]
      }
    }
  }
  dependsOn: [
    blobContributor
    vaultSecretsUser
    registryPull
  ]
}

resource worker 'Microsoft.App/containerApps@2024-03-01' = {
  name: '${namePrefix}-worker'
  location: location
  tags: tags
  identity: identities
  properties: {
    environmentId: environment.id
    workloadProfileName: 'Consumption'
    configuration: {
      activeRevisionsMode: 'Single'
      registries: registries
      secrets: secrets
    }
    template: {
      // Lets a worker finish or hand back its claimed run before it is stopped.
      terminationGracePeriodSeconds: 120
      containers: [
        {
          name: 'worker'
          image: image
          args: [
            'worker'
          ]
          resources: {
            cpu: json('2.0')
            memory: '4Gi'
          }
          env: concat(commonEnv, [
            {
              name: 'ACCELERATOR_ROLE'
              value: 'worker'
            }
            {
              name: 'ACCELERATOR_WORKER_CONCURRENCY'
              value: string(workerConcurrency)
            }
          ])
        }
      ]
      scale: {
        minReplicas: workerMinReplicas
        maxReplicas: workerMaxReplicas
        rules: [
          {
            // KEDA PostgreSQL scaler over the shared queue tables.
            name: 'queue-depth'
            custom: {
              type: 'postgresql'
              metadata: {
                query: 'SELECT (SELECT COUNT(*) FROM runs WHERE status IN (\'queued\', \'running\')) + (SELECT COUNT(*) FROM generation_jobs WHERE status IN (\'queued\', \'running\'))'
                targetQueryValue: string(workItemsPerWorker)
                activationTargetQueryValue: '0'
              }
              auth: [
                {
                  secretRef: 'database-url'
                  triggerParameter: 'connection'
                }
              ]
            }
          }
        ]
      }
    }
  }
  dependsOn: [
    blobContributor
    vaultSecretsUser
    registryPull
  ]
}

resource migrate 'Microsoft.App/jobs@2024-03-01' = {
  name: '${namePrefix}-migrate'
  location: location
  tags: tags
  identity: identities
  properties: {
    environmentId: environment.id
    workloadProfileName: 'Consumption'
    configuration: {
      triggerType: 'Manual'
      replicaTimeout: 900
      replicaRetryLimit: 1
      manualTriggerConfig: {
        parallelism: 1
        replicaCompletionCount: 1
      }
      registries: registries
      secrets: secrets
    }
    template: {
      containers: [
        {
          name: 'migrate'
          image: image
          args: [
            'migrate'
          ]
          resources: {
            cpu: json('0.5')
            memory: '1Gi'
          }
          env: commonEnv
        }
      ]
    }
  }
  dependsOn: [
    vaultSecretsUser
    registryPull
  ]
}

output apiUrl string = 'https://${api.properties.configuration.ingress.fqdn}'
output postgresHost string = postgres.properties.fullyQualifiedDomainName
output blobEndpoint string = storage.properties.primaryEndpoints.blob
output keyVaultName string = vault.name
output managedIdentityClientId string = identity.properties.clientId
output migrateJobName string = migrate.name
