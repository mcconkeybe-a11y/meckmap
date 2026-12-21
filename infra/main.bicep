// MeckMap data platform: Postgres (PostGIS) + a Function App that keeps it current
// and serves the per-parcel API. Deploy into one resource group.
@description('Short lowercase name used for every resource, e.g. meckmap')
param name string = 'meckmap'
param location string = resourceGroup().location
param dbAdminUser string = 'meckadmin'
@secure()
param dbAdminPassword string
@secure()
@description('MLS Grid access token. Stored only as a Function App setting.')
param mlsGridToken string
@description('Comma-separated sign-in emails allowed to use MeckMap')
param appUsers string
@description('Comma-separated sign-in emails that are Canopy MLS licensees (a subset of appUsers)')
param mlsUsers string
@description('Entra app registration (client) ID that MeckMap signs in with')
param entraClientId string
@description('Web address MeckMap is served from, for CORS')
param siteOrigin string

var suffix = uniqueString(resourceGroup().id)
var dbName = 'meckmap'

resource pg 'Microsoft.DBforPostgreSQL/flexibleServers@2023-12-01-preview' = {
  name: '${name}-pg-${suffix}'
  location: location
  sku: { name: 'Standard_B1ms', tier: 'Burstable' }
  properties: {
    version: '16'
    administratorLogin: dbAdminUser
    administratorLoginPassword: dbAdminPassword
    storage: { storageSizeGB: 32, autoGrow: 'Enabled' }
    backup: { backupRetentionDays: 14, geoRedundantBackup: 'Disabled' }
    highAvailability: { mode: 'Disabled' }
  }
  resource db 'databases' = { name: dbName }
  resource ext 'configurations' = {
    name: 'azure.extensions'
    properties: { value: 'POSTGIS', source: 'user-override' }
  }
  // The Function App has no fixed address on this plan, so the database accepts
  // connections from Azure services; the password and TLS do the gatekeeping.
  resource fw 'firewallRules' = {
    name: 'AllowAzureServices'
    properties: { startIpAddress: '0.0.0.0', endIpAddress: '0.0.0.0' }
  }
}

resource storage 'Microsoft.Storage/storageAccounts@2023-05-01' = {
  name: take('${name}st${suffix}', 24)
  location: location
  sku: { name: 'Standard_LRS' }
  kind: 'StorageV2'
  properties: { allowBlobPublicAccess: false, minimumTlsVersion: 'TLS1_2' }
  resource blob 'blobServices' = {
    name: 'default'
    resource deploy 'containers' = { name: 'deploy' }
  }
}

resource insights 'Microsoft.Insights/components@2020-02-02' = {
  name: '${name}-insights'
  location: location
  kind: 'web'
  properties: { Application_Type: 'web' }
}

resource plan 'Microsoft.Web/serverfarms@2023-12-01' = {
  name: '${name}-plan'
  location: location
  kind: 'functionapp'
  sku: { name: 'FC1', tier: 'FlexConsumption' }
  properties: { reserved: true }
}

var storageConn = 'DefaultEndpointsProtocol=https;AccountName=${storage.name};AccountKey=${storage.listKeys().keys[0].value};EndpointSuffix=${environment().suffixes.storage}'

resource api 'Microsoft.Web/sites@2023-12-01' = {
  name: '${name}-api-${suffix}'
  location: location
  kind: 'functionapp,linux'
  properties: {
    serverFarmId: plan.id
    httpsOnly: true
    functionAppConfig: {
      deployment: {
        storage: {
          type: 'blobContainer'
          value: '${storage.properties.primaryEndpoints.blob}deploy'
          authentication: {
            type: 'StorageAccountConnectionString'
            storageAccountConnectionStringName: 'DEPLOYMENT_STORAGE_CONNECTION_STRING'
          }
        }
      }
      scaleAndConcurrency: { maximumInstanceCount: 40, instanceMemoryMB: 2048 }
      runtime: { name: 'python', version: '3.11' }
    }
    siteConfig: {
      cors: { allowedOrigins: [ siteOrigin ], supportCredentials: false }
      appSettings: [
        { name: 'AzureWebJobsStorage', value: storageConn }
        { name: 'DEPLOYMENT_STORAGE_CONNECTION_STRING', value: storageConn }
        { name: 'APPLICATIONINSIGHTS_CONNECTION_STRING', value: insights.properties.ConnectionString }
        { name: 'DATABASE_URL', value: 'host=${pg.properties.fullyQualifiedDomainName} dbname=${dbName} user=${dbAdminUser} password=${dbAdminPassword} sslmode=require' }
        { name: 'MLSGRID_TOKEN', value: mlsGridToken }
        { name: 'APP_USERS', value: appUsers }
        { name: 'MLS_USERS', value: mlsUsers }
        { name: 'AUTH_ENABLED', value: 'true' }
      ]
    }
  }
  // Every API call must carry a Microsoft sign-in token from the JCB tenant.
  resource auth 'config' = {
    name: 'authsettingsV2'
    properties: {
      globalValidation: { requireAuthentication: true, unauthenticatedClientAction: 'Return401' }
      identityProviders: {
        azureActiveDirectory: {
          enabled: true
          registration: {
            clientId: entraClientId
            openIdIssuer: '${environment().authentication.loginEndpoint}${tenant().tenantId}/v2.0'
          }
          validation: { allowedAudiences: [ entraClientId, 'api://${entraClientId}' ] }
        }
      }
    }
  }
}

output apiUrl string = 'https://${api.properties.defaultHostName}/api'
output functionApp string = api.name
output postgresHost string = pg.properties.fullyQualifiedDomainName
