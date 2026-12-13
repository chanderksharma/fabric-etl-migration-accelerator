import { UserThrownError } from "@microsoft/fabric-user-data-functions";

/**
 * Structural views of the Rayfin invocation context used by the feature
 * modules. `function_app.ts` keeps the concrete `RayfinContext` aliases on the
 * registered handlers, because the Rayfin metadata generator reads the token
 * audiences from those parameter types.
 */
export interface SecretSource {
  getSecret(name: string): string | undefined;
}

export interface CallerContext extends SecretSource {
  readonly user: { readonly id: string };
}

export interface FabricCallContext extends CallerContext {
  readonly Tokens: Readonly<{ Fabric: string; Storage: string }>;
}

export const graphAudience = "https://graph.microsoft.com" as const;

export interface GraphCallContext extends CallerContext {
  readonly Tokens: Readonly<{ Storage: string; [graphAudience]: string }>;
}

export function requiredSecret(ctx: SecretSource, name: string): string {
  const value = ctx.getSecret(name);
  if (!value) {
    throw new UserThrownError(`The deployed app is missing the ${name} configuration.`);
  }
  return value;
}
