import {
  CanActivate,
  ExecutionContext,
  ForbiddenException,
  Injectable,
  NotFoundException,
  SetMetadata,
  UnauthorizedException,
} from '@nestjs/common';
import { Reflector } from '@nestjs/core';
import { InjectRepository } from '@nestjs/typeorm';
import { isUUID } from 'class-validator';
import { Repository } from 'typeorm';

import { TeamMember, TeamRole } from '../teams/team.entities';

const TEAM_ROLE_KEY = 'teamRole';
const RANK: Record<TeamRole, number> = { member: 0, admin: 1, owner: 2 };

/** Minimum role the caller needs in the team addressed by the route. */
export const RequireRole = (role: TeamRole) => SetMetadata(TEAM_ROLE_KEY, role);

/**
 * Checks the caller's membership in the team named by the `teamId` route
 * parameter. Account-level routes, which have no `teamId`, only need a
 * signed-in user.
 */
@Injectable()
export class TeamRoleGuard implements CanActivate {
  constructor(
    private readonly reflector: Reflector,
    @InjectRepository(TeamMember) private readonly members: Repository<TeamMember>,
  ) {}

  async canActivate(context: ExecutionContext): Promise<boolean> {
    const request = context.switchToHttp().getRequest();
    if (!request.user) {
      throw new UnauthorizedException();
    }
    const { teamId } = request.params;
    if (!teamId) {
      return true;
    }
    if (!isUUID(teamId)) {
      throw new NotFoundException('Team not found');
    }
    const membership = await this.members.findOne({
      where: { teamId, userId: request.user.id },
    });
    if (!membership) {
      throw new NotFoundException('Team not found');
    }
    const required =
      this.reflector.get<TeamRole | undefined>(TEAM_ROLE_KEY, context.getHandler()) ?? 'member';
    if (RANK[membership.role] < RANK[required]) {
      throw new ForbiddenException(`This action needs the ${required} role`);
    }
    request.membership = membership;
    return true;
  }
}
