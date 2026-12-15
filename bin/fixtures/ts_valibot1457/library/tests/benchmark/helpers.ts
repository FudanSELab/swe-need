export async function load(name: string): Promise<any> {
  try {
    const m: any = await import(`../../src/actions/${name}/${name}.ts`);
    return m[name];
  } catch {
    return undefined;
  }
}

export function run(action: any, value: string): string {
  return action['~run']({ typed: true, value }, {}).value;
}
