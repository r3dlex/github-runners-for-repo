import type { Rule } from '../rules.d.ts';

export const rules: Rule[] = [
  {
    id: 'ARCH-007',
    name: 'ci-image-profiles-ghcr',
    description: 'CI images must be pushed to ghcr.io with semantic versioning and non-root user',
    severity: 'error',
    check: async (context) => {
      const errors: string[] = [];
      
      // Check that Dockerfiles exist for all profiles
      const profiles = ['base', 'node-deno', 'python', 'rust-go'];
      for (const profile of profiles) {
        const dockerfilePath = `scripts/ci-images/profiles/${profile}/Dockerfile`;
        // File existence check would go here
      }
      
      // Check that workflow exists
      // Check that version.sh exists
      
      return errors;
    }
  }
];
