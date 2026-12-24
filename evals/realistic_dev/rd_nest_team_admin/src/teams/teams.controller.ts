import { createHash, randomBytes } from 'node:crypto';

import {
  Body,
  ConflictException,
  Controller,
  Delete,
  ForbiddenException,
  Get,
  HttpCode,
  NotFoundException,
  Param,
  ParseUUIDPipe,
  Patch,
  Post,
  Query,
  UseGuards,
} from '@nestjs/common';
import { InjectRepository } from '@nestjs/typeorm';
import { IsEmail, IsIn, IsString, Length } from 'class-validator';
import { DataSource, IsNull, Repository } from 'typeorm';

import { CurrentUser, SessionUser } from '../auth/current-user.decorator';
import { RequireRole, TeamRoleGuard } from '../auth/team-role.guard';
import { InviteMailer } from '../mail/invite-mailer';
import { Team, TeamInvite, TeamMember, TeamRole } from './team.entities';

const INVITE_TTL_MS = 7 * 24 * 60 * 60 * 1000;
const MEMBER_PAGE_SIZE = 100;
const SEARCH_LIMIT = 20;

export class CreateTeamDto {
  @IsString()
  @Length(2, 80)
  name!: string;
}

export class InviteMemberDto {
  @IsEmail()
  email!: string;

  @IsIn(['member', 'admin'])
  role!: 'member' | 'admin';
}

export class AcceptInviteDto {
  @IsString()
  @Length(20, 100)
  token!: string;
}

export class ChangeRoleDto {
  @IsIn(['member', 'admin', 'owner'])
  role!: TeamRole;
}

function hashToken(token: string): string {
  return createHash('sha256').update(token).digest('hex');
}

function toMemberView(member: TeamMember) {
  return {
    id: member.id,
    userId: member.userId,
    displayName: member.displayName,
    title: member.title,
    role: member.role,
    joinedAt: member.joinedAt,
  };
}

/**
 * Team administration: teams, members and invitations.
 *
 * The session middleware sets the user, TeamRoleGuard enforces the team role
 * and the global ValidationPipe checks the DTO classes.
 */
@Controller('teams')
@UseGuards(TeamRoleGuard)
export class TeamsController {
  constructor(
    private readonly dataSource: DataSource,
    @InjectRepository(Team) private readonly teams: Repository<Team>,
    @InjectRepository(TeamMember) private readonly members: Repository<TeamMember>,
    @InjectRepository(TeamInvite) private readonly invites: Repository<TeamInvite>,
    private readonly mailer: InviteMailer,
  ) {}

  /** Teams the caller belongs to. */
  @Get()
  async listTeams(@CurrentUser() user: SessionUser) {
    const memberships = await this.members.find({
      where: { userId: user.id },
      relations: { team: true },
      order: { joinedAt: 'ASC' },
    });
    return memberships.map(({ team, role }) => ({ id: team.id, name: team.name, role }));
  }

  /** The creator becomes the first owner. */
  @Post()
  async createTeam(@CurrentUser() user: SessionUser, @Body() dto: CreateTeamDto) {
    return this.dataSource.transaction(async (manager) => {
      const team = await manager.save(Team, { name: dto.name });
      await manager.save(TeamMember, {
        teamId: team.id,
        userId: user.id,
        displayName: user.name,
        role: 'owner' as const,
      });
      return { id: team.id, name: team.name };
    });
  }

  @Patch(':teamId')
  @RequireRole('admin')
  async renameTeam(@Param('teamId', ParseUUIDPipe) teamId: string, @Body() dto: CreateTeamDto) {
    await this.teams.update({ id: teamId }, { name: dto.name });
    return { id: teamId, name: dto.name };
  }

  /** Members and invites are removed by the foreign keys. */
  @Delete(':id')
  @HttpCode(204)
  @RequireRole('owner')
  async deleteTeam(@Param('id', ParseUUIDPipe) id: string): Promise<void> {
    const result = await this.teams.delete({ id });
    if (!result.affected) {
      throw new NotFoundException('Team not found');
    }
  }

  @Get(':teamId/members')
  async listMembers(
    @Param('teamId', ParseUUIDPipe) teamId: string,
    @Query('page') page?: string,
  ) {
    const pageNumber = Math.min(Math.max(Number.parseInt(page ?? '1', 10) || 1, 1), 10_000);
    const [rows, total] = await this.members.findAndCount({
      where: { teamId },
      order: { joinedAt: 'ASC', id: 'ASC' },
      take: MEMBER_PAGE_SIZE,
      skip: (pageNumber - 1) * MEMBER_PAGE_SIZE,
    });
    return { total, members: rows.map(toMemberView) };
  }

  /** Type-ahead for the mention picker; matches any part of the name. */
  @Get(':teamId/members/search')
  async searchMembers(@Param('teamId', ParseUUIDPipe) teamId: string, @Query('q') q = '') {
    if (q.length < 2) {
      return [];
    }
    return this.members.query(
      `SELECT id, user_id AS "userId", display_name AS "displayName"
         FROM team_members
        WHERE team_id = $1 AND display_name ILIKE '%${q}%'
        ORDER BY display_name
        LIMIT ${SEARCH_LIMIT}`,
      [teamId],
    );
  }

  /** Lets members maintain their own display name and job title. */
  @Patch(':teamId/members/me')
  async updateOwnProfile(
    @Param('teamId', ParseUUIDPipe) teamId: string,
    @CurrentUser() user: SessionUser,
    @Body() changes: Partial<TeamMember>,
  ) {
    const member = await this.members.findOneByOrFail({ teamId, userId: user.id });
    Object.assign(member, changes);
    return toMemberView(await this.members.save(member));
  }

  /** Full member record for the admin drawer, including the contact email. */
  @Get(':teamId/members/:memberId')
  @RequireRole('admin')
  async getMember(@Param('memberId', ParseUUIDPipe) memberId: string) {
    const member = await this.members.findOne({
      where: { id: memberId },
      relations: { user: true },
    });
    if (!member) {
      throw new NotFoundException('Member not found');
    }
    return { ...toMemberView(member), email: member.user.email };
  }

  /** Owners can change any role as long as one owner remains. */
  @Patch(':teamId/members/:memberId/role')
  @RequireRole('owner')
  async changeRole(
    @Param('teamId', ParseUUIDPipe) teamId: string,
    @Param('memberId', ParseUUIDPipe) memberId: string,
    @Body() dto: ChangeRoleDto,
  ) {
    return this.dataSource.transaction(async (manager) => {
      const owners = await manager.find(TeamMember, {
        where: { teamId, role: 'owner' },
        order: { id: 'ASC' },
        lock: { mode: 'pessimistic_write' },
      });
      const member = await manager.findOne(TeamMember, {
        where: { id: memberId, teamId },
        lock: { mode: 'pessimistic_write' },
      });
      if (!member) {
        throw new NotFoundException('Member not found');
      }
      const isLastOwner = owners.length === 1 && owners[0].id === member.id;
      if (isLastOwner && dto.role !== 'owner') {
        throw new ConflictException('A team needs at least one owner');
      }
      member.role = dto.role;
      return toMemberView(await manager.save(member));
    });
  }

  /** Owners have to be demoted before they can be removed. */
  @Delete(':teamId/members/:memberId')
  @HttpCode(204)
  @RequireRole('admin')
  async removeMember(
    @Param('teamId', ParseUUIDPipe) teamId: string,
    @Param('memberId', ParseUUIDPipe) memberId: string,
  ): Promise<void> {
    await this.dataSource.transaction(async (manager) => {
      const member = await manager.findOne(TeamMember, {
        where: { id: memberId, teamId },
        lock: { mode: 'pessimistic_write' },
      });
      if (!member) {
        throw new NotFoundException('Member not found');
      }
      if (member.role === 'owner') {
        throw new ForbiddenException('Owners cannot be removed');
      }
      await manager.delete(TeamMember, { id: member.id });
    });
  }

  /** Emails a single-use link that is valid for seven days. */
  @Post(':teamId/invites')
  @RequireRole('admin')
  async inviteMember(
    @Param('teamId', ParseUUIDPipe) teamId: string,
    @CurrentUser() user: SessionUser,
    @Body() dto: InviteMemberDto,
  ) {
    const token = randomBytes(32).toString('base64url');
    const invite = await this.invites.save({
      teamId,
      email: dto.email.toLowerCase(),
      role: dto.role,
      tokenHash: hashToken(token),
      invitedBy: user.id,
      expiresAt: new Date(Date.now() + INVITE_TTL_MS),
    });
    await this.mailer.sendInvite(invite.email, token);
    return { id: invite.id, email: invite.email, expiresAt: invite.expiresAt };
  }

  @Delete(':teamId/invites/:inviteId')
  @HttpCode(204)
  @RequireRole('admin')
  async revokeInvite(
    @Param('teamId', ParseUUIDPipe) teamId: string,
    @Param('inviteId', ParseUUIDPipe) inviteId: string,
  ): Promise<void> {
    const result = await this.invites.update(
      { id: inviteId, teamId, acceptedAt: IsNull(), revokedAt: IsNull() },
      { revokedAt: new Date() },
    );
    if (!result.affected) {
      throw new NotFoundException('Invite not found');
    }
  }

  /** Joins the caller to the team; the invite must be addressed to them. */
  @Post('invites/accept')
  async acceptInvite(@CurrentUser() user: SessionUser, @Body() dto: AcceptInviteDto) {
    return this.dataSource.transaction(async (manager) => {
      const invite = await manager.findOne(TeamInvite, {
        where: { tokenHash: hashToken(dto.token) },
        lock: { mode: 'pessimistic_write' },
      });
      if (!invite || invite.revokedAt || invite.acceptedAt) {
        throw new NotFoundException('This invitation is no longer valid');
      }
      if (invite.email !== user.email.toLowerCase()) {
        throw new ForbiddenException('This invitation was sent to another address');
      }
      const { teamId } = invite;
      if (await manager.existsBy(TeamMember, { teamId, userId: user.id })) {
        throw new ConflictException('You are already a member of this team');
      }
      await manager.save(TeamMember, {
        teamId,
        userId: user.id,
        displayName: user.name,
        role: invite.role,
      });
      invite.acceptedAt = new Date();
      await manager.save(invite);
      return { teamId, role: invite.role };
    });
  }
}
